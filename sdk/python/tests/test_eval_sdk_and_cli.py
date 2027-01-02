"""End-to-end TDD contract tests for the Python Eval SDK and `aof eval` local CLI (P0 #2).

Tests public SDK & CLI seams:
1. Few-line `Eval` definition with sync/async tasks, `TaskOutput` + `ToolCall`, built-in zero-LLM
   scorers (`exact_match`, `structured_assertions`, `tool_trajectory`, `source_attribution`), and
   custom `@scorer` functions (`custom.<name>` namespacing + Fail-Closed error classification).
2. Multi-trial (`trials=3`) `strict-v1` Wire v1 assembly and async concurrency.
3. Loopback SSRF guard on `ControlPlaneClient` (blocks remote control-plane URLs unless explicitly opted in).
4. Live end-to-end `aof eval --push` over BOTH:
   - Loopback HTTP (`127.0.0.1` ephemeral local server wrapping FastAPI Control Plane)
   - Zero-port Desktop IPC (`DesktopIPCServer` Named Pipe on Windows / UDS on POSIX)
   verifying `LOCAL_SDK` + `SELF_REPORTED` ingestion and `DIRECT` Side-by-Side Diff Workbench pairing!
"""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import os
from pathlib import Path
import threading
import uuid

import pytest

from aof_eval_sdk import (
    ControlPlaneClient,
    Eval,
    EvalCase,
    Score,
    TaskOutput,
    ToolCall,
    exact_match,
    run_eval,
    scorer,
    source_attribution,
    structured_assertions,
    tool_trajectory,
)
from aof_eval_sdk.cli import main as aof_cli_main


def test_python_sdk_sync_async_builtin_scorers_custom_scorer_and_multitrial():
    @scorer
    def concise_answer(output, expected, input) -> float:
        ans = output.get("answer", "") if isinstance(output, dict) else str(output)
        return 1.0 if 0 < len(ans) <= 120 else 0.0

    @scorer(name="keyword_grounded", threshold=0.8)
    async def async_grounded(output, case: EvalCase) -> Score:
        ok = isinstance(output, dict) and output.get("order_id") == "1024"
        return Score(value=1.0 if ok else 0.0, reason=None if ok else "missing order_id")

    async def agent_task(inp: dict) -> TaskOutput:
        await asyncio.sleep(0.002)
        if inp.get("query") == "order":
            return TaskOutput(
                output={"order_id": "1024", "answer": "Order 1024 shipped today."},
                tools=[
                    ToolCall(
                        name="lookup_order",
                        arguments={"order_id": "1024"},
                        result={"status": "shipped"},
                    )
                ],
                contexts=["doc:orders:1024"],
                prompt_tokens=30,
                completion_tokens=15,
                cost_usd="0.000090",
            )
        return TaskOutput(
            output={"order_id": "1024", "answer": "Refunds within 30 days."},
            tools=[],
            contexts=["doc:policy:refunds"],
            prompt_tokens=20,
            completion_tokens=10,
            cost_usd="0.000060",
        )

    suite = Eval(
        name="support-inner-loop",
        project="support-agent",
        data=[
            EvalCase(
                case_key="order-1024",
                category="orders",
                is_critical=True,
                input={"query": "order"},
                expected_output={
                    "$aof_assertions": {
                        "version": 1,
                        "all": [
                            {"op": "eq", "path": ["order_id"], "value": "1024"},
                            {"op": "length", "path": ["answer"], "min": 5, "max": 120},
                        ],
                    }
                },
                expected_tools=[{"name": "lookup_order", "arguments": {"order_id": "1024"}}],
                expected_contexts=["doc:orders:1024"],
            ),
            EvalCase(
                case_key="refund-exact",
                category="policy",
                is_critical=False,
                input={"query": "refund"},
                expected_output={"order_id": "1024", "answer": "Refunds within 30 days."},
                expected_contexts=["doc:policy:refunds"],
            ),
        ],
        task=agent_task,
        scorers=[
            structured_assertions(),
            exact_match(),
            tool_trajectory(),
            source_attribution(recall_k=1),
            concise_answer,
            async_grounded,
        ],
        trials=2,
        max_concurrency=2,
    )

    res = run_eval(suite)
    assert res.report["schema_version"] == 1
    run_doc = res.report["run"]
    assert run_doc["status"] == "COMPLETED"
    assert run_doc["total_trials"] == 2
    assert run_doc["trial_index"] == 1
    assert run_doc["env_fingerprint_json"]["aof_sampling"]["aggregation_policy"] == "strict-v1"
    assert run_doc["metrics_json"]["StructuredAssertionPass"] == "1.000000"
    assert run_doc["metrics_json"]["ExactMatch"] == "1.000000"
    assert run_doc["metrics_json"]["ToolSequenceMatch"] == "1.000000"
    assert run_doc["metrics_json"]["SourceAttributionAccuracy"] == "1.000000"
    assert run_doc["metrics_json"]["Recall@1"] == "1.000000"
    assert run_doc["metrics_json"]["custom.concise_answer"] == "1.000000"
    assert run_doc["metrics_json"]["custom.keyword_grounded"] == "1.000000"
    assert run_doc["prompt_tokens"] == 100
    assert run_doc["completion_tokens"] == 50
    assert run_doc["estimated_cost_usd"] == "0.000300"


def test_python_sdk_fail_closed_on_task_or_scorer_exception_and_remote_url_guard():
    @scorer
    def broken_scorer(output) -> float:
        return float("nan")

    suite = Eval(
        name="fail-closed-suite",
        data=[EvalCase(case_key="c1", input={"q": "hi"}, expected_output={"a": "hi"})],
        task=lambda inp: {"a": "hi"},
        scorers=[exact_match(), broken_scorer],
    )
    res = run_eval(suite)
    assert res.report["run"]["status"] == "ERROR"
    assert res.report["cases"][0]["status"] == "ERROR"
    assert "broken_scorer" in (res.report["cases"][0]["failure_reason"] or "")

    # Loopback SSRF guard: remote control-plane URL rejected by default!
    with pytest.raises(ValueError, match="loopback"):
        ControlPlaneClient(api_url="https://evil.example.com", token="aof_tok_dummy")


def _start_fastapi_http_bridge(test_client) -> tuple[str, ThreadingHTTPServer]:
    """Expose FastAPI TestClient over a real 127.0.0.1 ephemeral TCP port for stdlib CLI push tests."""

    class _BridgeHandler(BaseHTTPRequestHandler):
        def _forward(self, method: str) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length > 0 else b""
            fwd_headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower() not in ("host", "content-length", "connection")
            }
            resp = test_client.request(method, self.path, content=body, headers=fwd_headers)
            self.send_response(resp.status_code)
            self.send_header("Content-Type", resp.headers.get("content-type", "application/json"))
            self.send_header("Content-Length", str(len(resp.content)))
            self.end_headers()
            self.wfile.write(resp.content)

        def do_GET(self) -> None:  # noqa: N802
            self._forward("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._forward("POST")

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _BridgeHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{port}", server


def test_aof_eval_cli_end_to_end_push_over_loopback_http_and_desktop_named_pipe(tmp_path: Path):
    from fastapi.testclient import TestClient

    from app.core.config import Settings
    from app.desktop_ipc import DesktopIPCServer
    from app.main import create_app

    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/cli_e2e.db",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        bootstrap_admin_password=None,
        jwt_secret_key=None,
        agentopsflow_master_key=None,
        enable_background_reconciler=False,
    )
    app = create_app(settings)
    with TestClient(app) as tc:
        wid = app.state.bootstrap_workspace_id
        pwd = (tmp_path / "bootstrap_admin_secret.txt").read_text().strip()
        login = tc.post(
            "/api/v1/auth/login",
            headers={"X-Workspace-Id": wid},
            json={"subject": settings.bootstrap_admin_subject, "password": pwd},
        )
        assert login.status_code == 200
        admin_headers = {
            "X-Workspace-Id": wid,
            "Authorization": f"Bearer {login.json()['access_token']}",
        }
        proj = tc.post(
            "/api/v1/projects",
            headers=admin_headers,
            json={"slug": "cli-agent", "name": "CLI Agent"},
        ).json()
        tok = tc.post(
            "/api/v1/agent-tokens",
            headers=admin_headers,
            json={"name": "cli-op", "role": "operator"},
        ).json()["token"]

        # Write a user Python eval script (v1 passes, v2 regresses).
        eval_script = tmp_path / "eval_my_agent.py"
        eval_script.write_text(
            """
import os
from aof_eval_sdk import Eval, EvalCase, TaskOutput, ToolCall, scorer, structured_assertions, tool_trajectory

@scorer
def non_empty(output) -> bool:
    return bool(output and output.get("answer"))

def my_agent(inp: dict) -> TaskOutput:
    regressed = os.environ.get("SIMULATE_REGRESSION") == "1"
    if regressed and inp["id"] == "1024":
        return TaskOutput(output={"order_id": "NONE", "answer": "Missing"}, tools=[])
    return TaskOutput(
        output={"order_id": inp["id"], "answer": f"Order {inp['id']} shipped"},
        tools=[ToolCall(name="lookup_order", arguments={"order_id": inp["id"]}, result={"ok": True})],
    )

suite = Eval(
    name="cli-order-suite",
    project="cli-agent",
    data=[
        EvalCase(
            case_key="case-1024",
            is_critical=True,
            input={"id": "1024"},
            expected_output={
                "$aof_assertions": {
                    "version": 1,
                    "all": [{"op": "eq", "path": ["order_id"], "value": "1024"}],
                }
            },
            expected_tools=[{"name": "lookup_order", "arguments": {"order_id": "1024"}}],
        )
    ],
    task=my_agent,
    scorers=[structured_assertions(), tool_trajectory(), non_empty],
)
""".strip(),
            encoding="utf-8",
        )

        # 1. Push Run 1 over 127.0.0.1 HTTP!
        api_url, http_srv = _start_fastapi_http_bridge(tc)
        try:
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            out_json_1 = tmp_path / "run1.json"
            rc1 = aof_cli_main(
                [
                    "eval",
                    str(eval_script),
                    "--push",
                    "--api-url",
                    api_url,
                    "--token",
                    tok,
                    "--output",
                    str(out_json_1),
                ],
                stdout=out_buf,
                stderr=err_buf,
            )
            assert rc1 == 0, err_buf.getvalue()
            assert "SELF_REPORTED" in out_buf.getvalue()
            assert out_json_1.is_file()
        finally:
            http_srv.shutdown()
            http_srv.server_close()

        # 2. Push Run 2 (with regression) over zero-port Desktop Named Pipe / UDS!
        pipe_path = (
            f"\\\\.\\pipe\\aof-sdk-test-{uuid.uuid4().hex[:10]}"
            if os.name == "nt"
            else str(tmp_path / "aof-sdk-test.sock")
        )
        ipc_srv = DesktopIPCServer(app, pipe_path)
        ipc_srv.start()
        try:
            out_buf2 = io.StringIO()
            err_buf2 = io.StringIO()
            old_reg = os.environ.get("SIMULATE_REGRESSION")
            os.environ["SIMULATE_REGRESSION"] = "1"
            try:
                rc2 = aof_cli_main(
                    [
                        "eval",
                        str(eval_script),
                        "--push",
                        "--pipe",
                        pipe_path,
                        "--token",
                        tok,
                        "--console-url",
                        "http://127.0.0.1:5173",
                    ],
                    stdout=out_buf2,
                    stderr=err_buf2,
                )
            finally:
                if old_reg is None:
                    os.environ.pop("SIMULATE_REGRESSION", None)
                else:
                    os.environ["SIMULATE_REGRESSION"] = old_reg
            assert rc2 == 1  # case failed -> non-zero inner-loop exit code!
            printed = out_buf2.getvalue()
            assert "comparison?base_run_id=" in printed
            assert "target_run_id=" in printed
        finally:
            ipc_srv.stop()

        # Verify both runs landed in Control Plane with LOCAL_SDK + SELF_REPORTED and DIRECT case diff!
        runs_resp = tc.get(
            f"/api/v1/eval-runs?project_id={proj['id']}",
            headers=admin_headers,
        ).json()
        assert runs_resp["total"] == 2
        latest_run, first_run = runs_resp["items"][0], runs_resp["items"][1]
        assert latest_run["origin"] == "LOCAL_SDK"
        assert latest_run["trust_level"] == "SELF_REPORTED"
        assert first_run["origin"] == "LOCAL_SDK"
        diff = tc.get(
            f"/api/v1/projects/{proj['id']}/case-diff",
            headers=admin_headers,
            params={
                "base_run_id": first_run["id"],
                "target_run_id": latest_run["id"],
                "transition": "PASS_TO_FAIL",
            },
        ).json()
        assert diff["total"] == 1
        assert diff["items"][0]["case_key"] == "case-1024"

        # 3. Cross-language delegation: `aof eval agent.eval.ts --push --pipe ...` into REAL FastAPI EvalReportIngestor!
        ts_sdk_url = (
            Path(__file__).resolve().parents[2] / "typescript" / "src" / "index.mjs"
        ).as_uri()
        ts_eval_file = tmp_path / "agent.eval.ts"
        ts_eval_file.write_text(
            f"""
import {{ defineEval, scorer, structuredAssertions, toolTrajectory }} from {ts_sdk_url!r}

interface QueryInput {{
  id: string
}}

const fastReply = scorer('fast_reply', ({{ output }}: {{ output: any }}): number => {{
  return typeof output?.answer === 'string' && output.answer.length > 0 ? 1 : 0
}})

export default defineEval<QueryInput>({{
  name: 'ts-cross-lang-suite',
  project: 'cli-agent',
  data: [
    {{
      case_key: 'ts-1024',
      is_critical: true,
      input: {{ id: '1024' }},
      expected_output: {{
        $aof_assertions: {{
          version: 1,
          all: [{{ op: 'eq', path: ['order_id'], value: '1024' }}],
        }},
      }},
      expected_tools: [{{ name: 'lookup_order', arguments: {{ order_id: '1024' }} }}],
    }},
  ],
  task: async (inp: QueryInput) => ({{
    output: {{ order_id: inp.id, answer: `Shipped ${{inp.id}}` }},
    tools: [{{ name: 'lookup_order', arguments: {{ order_id: inp.id }}, result: {{ ok: true }} }}],
  }}),
  scorers: [structuredAssertions(), toolTrajectory(), fastReply],
}})
""".strip(),
            encoding="utf-8",
        )
        pipe_ts = (
            f"\\\\.\\pipe\\aof-ts-real-{uuid.uuid4().hex[:10]}"
            if os.name == "nt"
            else str(tmp_path / "aof-ts-real.sock")
        )
        ipc_ts = DesktopIPCServer(app, pipe_ts)
        ipc_ts.start()
        try:
            out_ts = io.StringIO()
            err_ts = io.StringIO()
            rc_ts = aof_cli_main(
                ["eval", str(ts_eval_file), "--push", "--pipe", pipe_ts, "--token", tok],
                stdout=out_ts,
                stderr=err_ts,
            )
            assert rc_ts == 0, err_ts.getvalue()
            assert "ts-cross-lang-suite" in out_ts.getvalue()
        finally:
            ipc_ts.stop()

        runs_after_ts = tc.get(
            f"/api/v1/eval-runs?project_id={proj['id']}",
            headers=admin_headers,
        ).json()
        assert runs_after_ts["total"] == 3
        ts_run = runs_after_ts["items"][0]
        assert ts_run["origin"] == "LOCAL_SDK"
        assert ts_run["trust_level"] == "SELF_REPORTED"
        assert ts_run["integrity_status"] == "VERIFIED"
        assert ts_run["metrics_json"]["custom.fast_reply"] == "1.000000"
