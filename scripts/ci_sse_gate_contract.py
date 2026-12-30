#!/usr/bin/env python3
"""Public CI live contract check: W3C SSE SUT -> worker eval runner -> 5-state GateEngine.

Runs completely offline with zero external LLM calls:
1. Starts a local loopback HTTP server speaking W3C `text/event-stream` (SSE) on
   `/healthy` and `/regressed` across multi-turn conversations with token usage.
2. Executes the real worker script `infrastructure/jenkins/agent-untrusted/aof_eval_runner.py`
   as a subprocess (`shell=False`) with `sut_protocol='sse'` and custom `sut_sse` mappings.
3. Feeds the produced `eval_report.json` outputs (plus a missing-report check) into the
   real Control Plane `GateEngine` to assert PASS, FAIL, and Fail-Closed ERROR verdicts.
"""

from __future__ import annotations

from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.domains.quality_gates.engine import Evidence, GateEngine  # noqa: E402

RUNNER_PATH = ROOT / "infrastructure" / "jenkins" / "agent-untrusted" / "aof_eval_runner.py"


def _make_handler():
    class _SseAgentHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            conv_id = body.get("conversationId", "unknown")
            query = str(body.get("query") or body.get("question") or "")
            healthy = self.path == "/healthy"

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.end_headers()

            if healthy:
                chunks = [f"Reply({conv_id}): ", query]
                refs = [{"snippet": "Policy-30-Day-Refund"}]
            else:
                chunks = ["Sorry, I cannot help with that."]
                refs = []

            for chunk in chunks:
                frame = f"event: delta\ndata: {json.dumps({'payload': {'chunk': chunk}})}\n\n"
                self.wfile.write(frame.encode("utf-8"))
                self.wfile.flush()

            done_payload = {
                "refs": refs,
                "usage": {"prompt_tokens": 16, "completion_tokens": 8, "total_tokens": 24},
            }
            self.wfile.write(f"event: done\ndata: {json.dumps(done_payload)}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    return _SseAgentHandler


def _run_worker(dataset: Path, output: Path, sut_url: str, run_id: str, dsv_id: str) -> dict:
    plan = [
        {
            "provider": "deterministic",
            "enabled": True,
            "config": {
                "sut_url": sut_url,
                "timeout_seconds": 10,
                "sut_protocol": "sse",
                "sut_sse": {
                    "delta_events": ["delta"],
                    "done_events": ["done"],
                    "text_path": "payload.chunk",
                    "contexts_path": "refs",
                    "context_text_field": "snippet",
                    "session_id_field": "conversationId",
                    "done_sentinel": "[DONE]",
                },
            },
        }
    ]
    proc = subprocess.run(
        [
            sys.executable,
            str(RUNNER_PATH),
            "--dataset",
            str(dataset),
            "--output",
            str(output),
            "--pipeline-run-id",
            run_id,
            "--dataset-version-id",
            dsv_id,
            "--commit-sha",
            "a" * 40,
            "--engines-plan",
            json.dumps(plan),
        ],
        cwd=output.parent,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Worker runner failed: {proc.stdout}\n{proc.stderr}"
    return json.loads(output.read_text(encoding="utf-8"))


def _to_evidence(report: dict, *, content_hash: str) -> Evidence:
    cases = report["cases"]
    passed = sum(1 for c in cases if c["status"] == "PASS")
    rate = passed / len(cases) if cases else 0.0
    metrics = dict(report["run"].get("metrics_json") or {})
    metrics.setdefault("CriticalCasePassRate", f"{rate:.6f}")
    engines = report.get("engines") or []
    cfg_hash = str(
        report["run"].get("evaluator_config_hash")
        or (engines[0].get("config_sha256") if engines else "ci-sse-cfg")
    )
    return Evidence(
        project_id="ci-sse-contract",
        content_hash=content_hash,
        config_hash=cfg_hash,
        case_count=len(cases),
        metrics=metrics,
        status=report["run"]["status"],
        failure_reason=report["run"].get("failure_reason"),
    )


def main() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler())
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    dsv_id = str(uuid.uuid4())
    run_ok_id = "ci-sse-ok"
    run_bad_id = "ci-sse-bad"

    policy = SimpleNamespace(
        enabled=True,
        block_warning=False,
        allow_skipped_eval=False,
        rules_json=[
            {
                "id": "unit-tests",
                "source": "TEST",
                "metric": "failed",
                "comparison": "LE",
                "threshold": "0",
                "severity": "BLOCK",
            },
            {
                "id": "critical-sse",
                "source": "EVAL",
                "metric": "CriticalCasePassRate",
                "comparison": "GE",
                "threshold": "1",
                "severity": "BLOCK",
            },
        ],
    )

    try:
        with tempfile.TemporaryDirectory(prefix="aof-ci-sse-") as tmp:
            tmp_path = Path(tmp)
            cases = [
                {
                    "case_key": "sse-mt-1",
                    "is_critical": True,
                    "input_json": {"turns": ["Check order #1001", "Confirm refund window"]},
                    "expected_output_json": f"Reply(aof-{run_ok_id}-t1-sse-mt-1): Confirm refund window",
                    "expected_contexts_json": ["Policy-30-Day-Refund"],
                },
            ]
            dataset = tmp_path / "dataset.jsonl"
            dataset.write_text(
                "\n".join(json.dumps(c) for c in cases) + "\n", encoding="utf-8"
            )

            healthy_report = _run_worker(
                dataset, tmp_path / "healthy_report.json", f"{base}/healthy", run_ok_id, dsv_id
            )
            assert healthy_report["run"]["status"] == "COMPLETED"
            assert healthy_report["cases"][0]["status"] == "PASS"
            telemetry = healthy_report["cases"][0]["evidence_json"]["telemetry"]
            assert telemetry["ttft_ms"] is not None and Decimal(str(telemetry["ttft_ms"])) >= 0
            assert int(telemetry["total_tokens"]) == 48  # 2 turns x 24 tokens

            regressed_report = _run_worker(
                dataset, tmp_path / "regressed_report.json", f"{base}/regressed", run_bad_id, dsv_id
            )
            assert regressed_report["run"]["status"] == "COMPLETED"
            assert regressed_report["cases"][0]["status"] == "FAIL"

            ok_outcome = GateEngine.evaluate(
                policy, tests={"failed": 0}, target=_to_evidence(healthy_report, content_hash="h1")
            )
            assert (ok_outcome.verdict, ok_outcome.delivery) == ("PASS", "SUCCEEDED"), ok_outcome

            bad_outcome = GateEngine.evaluate(
                policy, tests={"failed": 0}, target=_to_evidence(regressed_report, content_hash="h1")
            )
            assert (bad_outcome.verdict, bad_outcome.delivery) == ("FAIL", "GATE_BLOCKED"), bad_outcome

            err_outcome = GateEngine.evaluate(policy, tests={"failed": 0}, missing_report=True)
            assert (
                err_outcome.verdict,
                err_outcome.classification,
                err_outcome.delivery,
            ) == ("ERROR", "MISSING_REPORT", "GATE_BLOCKED"), err_outcome

            print(
                f"SSE + GateEngine CI contract passed "
                f"(ttft_ms={telemetry['ttft_ms']}, tokens={telemetry['total_tokens']}, "
                f"healthy=PASS, regressed=FAIL, missing=ERROR/Fail-Closed)."
            )
            return 0
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
