"""Verification suite for Zero-Code SUT Request/Response Mapping Escape Hatch (`sut_http`)."""

from __future__ import annotations

import base64
import http.server
import importlib.util
import json
from pathlib import Path
import sys
import threading
from typing import Any

import pytest

from app.adapters.eval import (
    DeepEvalProvider,
    DeterministicEvalProvider,
    EvalReportIngestor,
    PromptfooProvider,
)
from app.adapters.eval.sut_protocol import validate_sut_protocol_config
from app.adapters.protocols import EvalBinding, EvalEngineSpec
from app.core.context import AccessContext
from app.core.eval_policy import EvalIngestionError
from app.schemas.blueprints import EvalEngineConfig

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER_DIR = REPO_ROOT / "infrastructure" / "jenkins" / "agent-untrusted"
if str(RUNNER_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNER_DIR))

_SPEC = importlib.util.spec_from_file_location(
    "aof_eval_runner_sut_http", RUNNER_DIR / "aof_eval_runner.py"
)
assert _SPEC and _SPEC.loader
runner_mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(runner_mod)

from aof_eval.promptfoo_engine import _build_promptfoo_config  # noqa: E402

CTX = AccessContext(
    principal="sut-mapping-tester",
    workspace_id="ws-sut-map",
    role="admin",
    correlation_id="corr-sut-map",
)


class _StubExternalAgentsHandler(http.server.BaseHTTPRequestHandler):
    requests_log: list[dict[str, Any]] = []

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, body: Any) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        hdrs = {k.lower(): v for k, v in self.headers.items()}
        self.__class__.requests_log.append(
            {"method": method, "path": self.path, "headers": hdrs, "body": payload}
        )

        if self.path == "/v1/chat/completions":
            if hdrs.get("authorization") != "Bearer sut-live-token-123":
                self._send_json(401, {"error": "unauthorized"})
                return
            msgs = payload.get("messages") or []
            last_msg = msgs[-1]["content"] if msgs else ""
            self._send_json(
                200,
                {
                    "id": "chatcmpl-ext-001",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": f"Order ORD-100 confirmed for: {last_msg}",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "lookup_order",
                                            "arguments": '{"order_id": "ORD-100"}',
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 20,
                        "completion_tokens": 12,
                        "total_tokens": 32,
                    },
                },
            )
            return

        if self.path == "/v1/chat-messages":
            # Dify quirk: turn 1 MUST send conversation_id == "", turn 2 MUST echo server conversation_id
            conv_in = payload.get("conversation_id", "")
            query = payload.get("query", "")
            if "second" in query.lower():
                if conv_in != "dify-conv-uuid-777":
                    self._send_json(400, {"error": f"expected dify-conv-uuid-777, got {conv_in!r}"})
                    return
                ans = "Follow-up refund approved within 30 days."
            else:
                if conv_in != "":
                    self._send_json(400, {"error": f"turn 1 expects empty conversation_id, got {conv_in!r}"})
                    return
                ans = "Initial refund policy located."
            self._send_json(
                200,
                {
                    "message_id": "dify-msg-01",
                    "conversation_id": "dify-conv-uuid-777",
                    "answer": ans,
                    "metadata": {
                        "retriever_resources": [
                            {"position": 1, "content": "Refunds are eligible within 30 days."}
                        ],
                        "usage": {
                            "prompt_tokens": 15,
                            "completion_tokens": 10,
                            "total_tokens": 25,
                            "total_price": "0.000250",
                            "currency": "USD",
                        },
                    },
                },
            )
            return

        if self.path == "/api/v2/custom-agent" and method == "PUT":
            if hdrs.get("x-tenant-id") != "eval-tenant":
                self._send_json(403, {"error": "missing tenant header"})
                return
            ask = ((payload.get("payload") or {}).get("ask")) or ""
            self._send_json(
                200,
                {
                    "meta": {"trace": "tr-custom-9"},
                    "data": {
                        "reply": {"status": "ok", "echo": ask},
                        "steps": [{"name": "search_kb", "args": {"topic": "billing"}}],
                    },
                },
            )
            return

        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")


@pytest.fixture()
def stub_sut_base_url():
    _StubExternalAgentsHandler.requests_log = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubExternalAgentsHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_control_plane_rejects_secret_leak_headers_and_non_sut_env_exfiltration() -> None:
    # 1. Plaintext Authorization or X-API-Key in headers is rejected (Fail Closed)
    with pytest.raises(EvalIngestionError, match="auth_env"):
        validate_sut_protocol_config(
            {"sut_http": {"headers": {"Authorization": "Bearer secret"}}},
            provider="deterministic",
        )
    synthetic_prefix_val = "sk-" + ("0" * 24)
    with pytest.raises(EvalIngestionError, match="secret-bearing"):
        validate_sut_protocol_config(
            {"sut_http": {"headers": {"X-Custom": synthetic_prefix_val}}},
            provider="deterministic",
        )

    # 2. Exfiltrating OPENAI_API_KEY or JENKINS_SECRET via auth_env is rejected
    for forbidden_env in ("OPENAI_API_KEY", "AOF_JUDGE_LLM_API_KEY", "JENKINS_ADMIN_PASSWORD"):
        with pytest.raises(EvalIngestionError, match="AOF_SUT_"):
            validate_sut_protocol_config(
                {"sut_http": {"auth_env": forbidden_env}},
                provider="deepeval",
            )
        with pytest.raises(ValueError, match="AOF_SUT_"):
            EvalEngineConfig(
                provider="deterministic",
                enabled=True,
                config={"sut_http": {"auth_env": forbidden_env}},
            )

    # 3. Valid AOF_SUT_API_KEY + preset passes Across all 3 providers and alters config_sha256
    det = DeterministicEvalProvider()
    plan_default = det.validate_and_plan(
        EvalEngineSpec(provider="deterministic", config={"sut_url": "http://127.0.0.1:8000/v1/chat/completions"}),
        allow_external_llm=False,
        has_local_llm=False,
    )
    plan_openai = det.validate_and_plan(
        EvalEngineSpec(
            provider="deterministic",
            config={
                "sut_url": "http://127.0.0.1:8000/v1/chat/completions",
                "sut_http": {"preset": "openai_chat", "auth_env": "AOF_SUT_API_KEY"},
            },
        ),
        allow_external_llm=False,
        has_local_llm=False,
    )
    assert plan_default.config_sha256 != plan_openai.config_sha256
    DeepEvalProvider().validate_and_plan(
        EvalEngineSpec(
            provider="deepeval",
            config={"sut_http": {"preset": "dify_chat", "auth_env": "AOF_SUT_DIFY_KEY"}},
        ),
        allow_external_llm=True,
        has_local_llm=True,
    )
    PromptfooProvider().validate_and_plan(
        EvalEngineSpec(
            provider="promptfoo",
            config={
                "target_url": "http://127.0.0.1:8000/v1/chat/completions",
                "sut_http": {"preset": "openai_chat", "auth_env": "AOF_SUT_API_KEY"},
            },
        ),
        allow_external_llm=False,
        has_local_llm=False,
    )


def test_zero_code_openai_chat_preset_with_auth_env_and_function_tool_calls(
    tmp_path: Path, monkeypatch, stub_sut_base_url: str
) -> None:
    monkeypatch.chdir(tmp_path)
    dataset_path = tmp_path / "dataset.jsonl"
    out_path = tmp_path / "report.json"
    case = {
        "case_key": "c1-openai",
        "input_json": {"question": "Check order ORD-100"},
        "expected_output_json": "Order ORD-100 confirmed for: Check order ORD-100",
        "expected_tools_json": [{"name": "lookup_order", "arguments": {"order_id": "ORD-100"}}],
        "is_critical": True,
    }
    dataset_path.write_text(json.dumps(case) + "\n", encoding="utf-8")

    det = DeterministicEvalProvider()
    plan = det.validate_and_plan(
        EvalEngineSpec(
            provider="deterministic",
            metrics=("ExactMatch", "ToolSelectionAccuracy", "ToolArgumentAccuracy", "CriticalCasePassRate"),
            config={
                "sut_url": f"{stub_sut_base_url}/v1/chat/completions",
                "sut_http": {"preset": "openai_chat", "auth_env": "AOF_SUT_API_KEY"},
            },
        ),
        allow_external_llm=False,
        has_local_llm=False,
    )
    plan_b64 = base64.b64encode(
        json.dumps([{"provider": "deterministic", "enabled": True, "version": None, "metrics": list(plan.metrics), "config": plan.config, "config_sha256": plan.config_sha256}]).encode("utf-8")
    ).decode("ascii")

    # 1. Missing AOF_SUT_API_KEY fails closed with ERROR (rc == 1)
    monkeypatch.delenv("AOF_SUT_API_KEY", raising=False)
    rc_missing = runner_mod.main(
        [
            "--dataset", str(dataset_path),
            "--output", str(out_path),
            "--pipeline-run-id", "11111111-1111-4111-8111-111111111111",
            "--dataset-version-id", "22222222-2222-4222-8222-222222222222",
            "--engines-plan", plan_b64,
        ]
    )
    assert rc_missing == 1
    err_doc = json.loads(out_path.read_text(encoding="utf-8"))
    assert err_doc["run"]["status"] == "ERROR"
    assert "SUT_MISSING_AUTH_ENV:AOF_SUT_API_KEY" in (err_doc["cases"][0]["failure_reason"] or "")

    # 2. Provide AOF_SUT_API_KEY -> untouched OpenAI endpoint passes ExactMatch & ToolArgumentAccuracy!
    monkeypatch.setenv("AOF_SUT_API_KEY", "sut-live-token-123")
    rc_ok = runner_mod.main(
        [
            "--dataset", str(dataset_path),
            "--output", str(out_path),
            "--pipeline-run-id", "11111111-1111-4111-8111-111111111111",
            "--dataset-version-id", "22222222-2222-4222-8222-222222222222",
            "--engines-plan", plan_b64,
        ]
    )
    assert rc_ok == 0
    ok_raw = out_path.read_bytes()
    ok_doc = json.loads(ok_raw.decode("utf-8"))
    assert ok_doc["run"]["status"] == "COMPLETED"
    assert ok_doc["run"]["prompt_tokens"] == 20
    assert ok_doc["run"]["completion_tokens"] == 12
    assert ok_doc["cases"][0]["status"] == "PASS"
    assert ok_doc["cases"][0]["metric_scores_json"]["ToolSelectionAccuracy"] == "1.000000"
    assert ok_doc["cases"][0]["metric_scores_json"]["ToolArgumentAccuracy"] == "1.000000"
    assert ok_doc["cases"][0]["external_trace_id"] == "chatcmpl-ext-001"

    # Ingest through Control Plane EvalReportIngestor cleanly
    ingestor = EvalReportIngestor(
        expected_hashes={"c1-openai": ok_doc["cases"][0]["input_hash"]},
        allow_external_llm=False,
    )
    import io

    report = ingestor.import_report(
        CTX,
        io.BytesIO(ok_raw),
        EvalBinding(
            pipeline_run_id="11111111-1111-4111-8111-111111111111",
            dataset_version_id="22222222-2222-4222-8222-222222222222",
            trial_index=1,
        ),
        expected_plans=(plan,),
    )
    assert report.run.status == "COMPLETED"


def test_zero_code_dify_multiturn_chaining_and_custom_put_mapping(
    tmp_path: Path, monkeypatch, stub_sut_base_url: str
) -> None:
    monkeypatch.chdir(tmp_path)
    # 1. Dify multi-turn chaining: turn 1 sends conversation_id="", turn 2 echoes dify-conv-uuid-777
    dify_ds = tmp_path / "dify.jsonl"
    dify_out = tmp_path / "dify_report.json"
    dify_case = {
        "case_key": "dify-mt-1",
        "input_json": {"turns": ["First refund question", "Second follow-up question"]},
        "expected_output_json": "Follow-up refund approved within 30 days.",
        "expected_contexts_json": ["Refunds are eligible within 30 days."],
        "is_critical": True,
    }
    dify_ds.write_text(json.dumps(dify_case) + "\n", encoding="utf-8")
    dify_plan = base64.b64encode(
        json.dumps(
            [
                {
                    "provider": "deterministic",
                    "enabled": True,
                    "metrics": ["ExactMatch", "SourceAttributionAccuracy"],
                    "config": {
                        "sut_url": f"{stub_sut_base_url}/v1/chat-messages",
                        "sut_http": {"preset": "dify_chat"},
                    },
                }
            ]
        ).encode("utf-8")
    ).decode("ascii")
    assert (
        runner_mod.main(
            [
                "--dataset", str(dify_ds),
                "--output", str(dify_out),
                "--pipeline-run-id", "11111111-1111-4111-8111-111111111111",
                "--dataset-version-id", "22222222-2222-4222-8222-222222222222",
                "--engines-plan", dify_plan,
            ]
        )
        == 0
    )
    dify_doc = json.loads(dify_out.read_text(encoding="utf-8"))
    assert dify_doc["cases"][0]["status"] == "PASS"
    assert dify_doc["cases"][0]["metric_scores_json"]["ExactMatch"] == "1.000000"
    assert dify_doc["cases"][0]["metric_scores_json"]["SourceAttributionAccuracy"] == "1.000000"
    assert dify_doc["run"]["prompt_tokens"] == 30
    assert dify_doc["run"]["completion_tokens"] == 20
    assert dify_doc["run"]["estimated_cost_usd"] == "0.000500"

    # 2. Custom PUT endpoint with headers, nested request_template, $aof_assertions, and LangGraph args tool call
    cust_ds = tmp_path / "custom.jsonl"
    cust_out = tmp_path / "custom_report.json"
    cust_case = {
        "case_key": "cust-put-1",
        "input_json": {"custom_q": "check billing"},
        "expected_output_json": {
            "$aof_assertions": {
                "version": 1,
                "all": [
                    {"op": "eq", "path": ["status"], "value": "ok"},
                    {"op": "eq", "path": ["echo"], "value": "check billing"},
                ],
            }
        },
        "expected_tools_json": [{"name": "search_kb", "arguments": {"topic": "billing"}}],
        "is_critical": True,
    }
    cust_ds.write_text(json.dumps(cust_case) + "\n", encoding="utf-8")
    cust_plan = base64.b64encode(
        json.dumps(
            [
                {
                    "provider": "deterministic",
                    "enabled": True,
                    "metrics": ["StructuredAssertionPass", "ToolArgumentAccuracy"],
                    "config": {
                        "sut_url": f"{stub_sut_base_url}/api/v2/custom-agent",
                        "sut_http": {
                            "preset": "custom",
                            "method": "PUT",
                            "headers": {"X-Tenant-Id": "eval-tenant"},
                            "input_prompt_path": "custom_q",
                            "request_template": {"payload": {"ask": "{{prompt}}"}},
                            "output_path": "data.reply",
                            "tools_path": "data.steps",
                            "trace_id_path": "meta.trace",
                        },
                    },
                }
            ]
        ).encode("utf-8")
    ).decode("ascii")
    assert (
        runner_mod.main(
            [
                "--dataset", str(cust_ds),
                "--output", str(cust_out),
                "--pipeline-run-id", "11111111-1111-4111-8111-111111111111",
                "--dataset-version-id", "22222222-2222-4222-8222-222222222222",
                "--engines-plan", cust_plan,
            ]
        )
        == 0
    )
    cust_doc = json.loads(cust_out.read_text(encoding="utf-8"))
    assert cust_doc["cases"][0]["status"] == "PASS"
    assert cust_doc["cases"][0]["metric_scores_json"]["StructuredAssertionPass"] == "1.000000"
    assert cust_doc["cases"][0]["metric_scores_json"]["ToolArgumentAccuracy"] == "1.000000"
    assert cust_doc["cases"][0]["external_trace_id"] == "tr-custom-9"


def test_promptfoo_config_applies_sut_http_preset_template_headers_and_output_path(
    monkeypatch,
) -> None:
    monkeypatch.setenv("AOF_SUT_PF_KEY", "pf-secret-token")
    cases = [{"case_key": "pf-1", "input_json": {"question": "Hello"}}]
    pf_doc = _build_promptfoo_config(
        cases,
        {
            "target_url": "http://127.0.0.1:8000/v1/chat/completions",
            "suites": ["blackbox_e2e", "redteam_prompt_injection"],
            "sut_protocol": "json",
            "sut_http": {
                "preset": "openai_chat",
                "auth_env": "AOF_SUT_PF_KEY",
                "headers": {"X-App": "demo"},
            },
        },
        has_llm_judge=False,
    )
    prov_cfg = pf_doc["providers"][0]["config"]
    assert prov_cfg["headers"]["Authorization"] == "Bearer pf-secret-token"
    assert prov_cfg["headers"]["X-App"] == "demo"
    assert "choices.0.message.content" in prov_cfg["transformResponse"]

    # Both blackbox_e2e and redteam_prompt_injection tests wrap inputs in OpenAI messages format
    for t_case in pf_doc["tests"]:
        rendered_in = json.loads(t_case["vars"]["input"])
        assert rendered_in["model"] == "default"
        assert isinstance(rendered_in["messages"], list) and rendered_in["messages"][0]["role"] == "user"
