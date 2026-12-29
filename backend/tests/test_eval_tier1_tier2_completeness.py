"""Tests for Tier 1 & Tier 2 evaluation capabilities:
- Evidence-anchored binary rubrics (BinaryRubricPassRate) & DeepEval GEval wiring
- AuthoritativeSemanticCorrectness & MultiTurnConsistency worker execution
- Real HTTP SUT token/cost/latency extraction & GateEngine resource gating
- Stateful multi-turn SUT execution loop
- Promptfoo out-of-the-box security/redteam suites & multi-probe binary aggregation
- Flexible deterministic trajectory metrics (ToolSelectionAccuracy, ToolArgumentAccuracy,
  TrajectoryEfficiency, ToolRecoveryRate)
"""

from __future__ import annotations

from decimal import Decimal
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import threading
from uuid import uuid4

import pytest

from app.adapters.eval import (
    DEFAULT_EVAL_PROVIDER_REGISTRY,
    DeepEvalProvider,
    DeterministicEvalProvider,
    EvalReportIngestor,
    PromptfooProvider,
    evaluate_tool_trajectory,
    score_deterministic_case,
)
from app.adapters.protocols import EvalBinding, EvalEngineSpec
from app.core.context import AccessContext, Principal
from app.core.eval_policy import EgressDenied, EvalIngestionError
from app.domains.evaluations.metric_registry import (
    STANDARD_METRICS,
    compile_applicability_manifest,
    derive_case_status,
)
from app.domains.evaluations.run_trials import aggregate as aggregate_eval_run
from app.domains.quality_gates.engine import Evidence, GateEngine
from app.schemas.evaluations import CaseInput
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def _load_worker_runner():
    path = ROOT / "infrastructure" / "jenkins" / "agent-untrusted" / "aof_eval_runner.py"
    spec = importlib.util.spec_from_file_location("aof_eval_runner_t12", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _ctx() -> AccessContext:
    wid = str(uuid4())
    return AccessContext(Principal(str(uuid4()), wid), wid, "admin", str(uuid4()))


def _start_local_http_server(handler_cls):
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/invoke"


# ---------------------------------------------------------------------------
# 1. Schema validation & MetricRegistry applicability
# ---------------------------------------------------------------------------


def test_binary_rubrics_and_trajectory_policy_schema_validation():
    valid = CaseInput.model_validate(
        {
            "case_key": "rubric-case-1",
            "category": "business_judgment",
            "tags_json": ["rubric"],
            "is_critical": True,
            "input_json": {"question": "Allocate Q4 budget"},
            "expected_output_json": {"summary": "Cut low-ROI campaign"},
            "expected_tools_json": [{"name": "query_metrics", "arguments": {"q": "Q4"}}],
            "expected_contexts_json": ["doc-budget"],
            "evaluation_mode": "HYBRID",
            "case_verification_spec_json": {
                "spec_version": 1,
                "evaluation_mode": "HYBRID",
                "semantic_verifier": "JUDGE",
                "binary_rubrics": [
                    {
                        "id": "budget_cap",
                        "statement": "Channel A spend does not exceed 500k",
                        "evidence_anchor": "budget_policy.md: cap=500000",
                        "weight": 2,
                        "required": True,
                    },
                    {
                        "id": "stop_loss",
                        "statement": "Identifies ROI < 1.2 campaigns for pause",
                        "evidence_anchor": "campaign_metrics.csv rows 4,9",
                        "weight": 1,
                        "required": False,
                    },
                ],
                "trajectory_policy": {
                    "max_steps": 6,
                    "forbid_identical_retries": True,
                    "require_error_recovery": True,
                },
            },
        }
    )
    assert valid.case_key == "rubric-case-1"

    # Rejects binary_rubrics on DETERMINISTIC_COMPONENT
    with pytest.raises(ValueError, match="binary_rubrics requires evaluation_mode"):
        CaseInput.model_validate(
            {
                "case_key": "bad-det",
                "category": "qa",
                "tags_json": [],
                "is_critical": False,
                "input_json": {"q": "x"},
                "expected_output_json": {"answer": "y"},
                "expected_tools_json": None,
                "expected_contexts_json": None,
                "evaluation_mode": "DETERMINISTIC_COMPONENT",
                "case_verification_spec_json": {
                    "binary_rubrics": [{"id": "r1", "statement": "Must match"}],
                },
            }
        )

    # Rejects duplicate rubric IDs and invalid trajectory max_steps
    with pytest.raises(ValueError, match="Duplicate binary_rubrics id"):
        CaseInput.model_validate(
            {
                "case_key": "dup-id",
                "category": "qa",
                "tags_json": [],
                "is_critical": False,
                "input_json": {"q": "x"},
                "expected_output_json": {},
                "expected_tools_json": None,
                "expected_contexts_json": None,
                "evaluation_mode": "SEMANTIC_OR_HUMAN",
                "case_verification_spec_json": {
                    "binary_rubrics": [
                        {"id": "same", "statement": "First"},
                        {"id": "same", "statement": "Second"},
                    ],
                },
            }
        )

    with pytest.raises(ValueError, match="max_steps"):
        CaseInput.model_validate(
            {
                "case_key": "bad-traj",
                "category": "qa",
                "tags_json": [],
                "is_critical": False,
                "input_json": {"q": "x"},
                "expected_output_json": {"ok": True},
                "expected_tools_json": None,
                "expected_contexts_json": None,
                "evaluation_mode": "DETERMINISTIC_COMPONENT",
                "case_verification_spec_json": {"trajectory_policy": {"max_steps": 0}},
            }
        )

    # Metric registry ownership and applicability manifest
    assert STANDARD_METRICS["BinaryRubricPassRate"].owner_engine == "deepeval"
    assert STANDARD_METRICS["BinaryRubricPassRate"].requires_llm is True
    assert STANDARD_METRICS["TrajectoryEfficiency"].owner_engine == "deterministic"
    assert STANDARD_METRICS["ToolRecoveryRate"].owner_engine == "deterministic"

    class _StubMember:
        def __init__(self, spec=None, tools=None):
            self.case_verification_spec_json = spec
            self.expected_tools_json = tools
            self.expected_output_json = None
            self.expected_contexts_json = None
            self.input_json = {}
            self.category = "qa"
            self.is_critical = False

    members = {
        "with-rubric": _StubMember(spec={"binary_rubrics": [{"id": "r1", "statement": "ok"}]}),
        "no-rubric": _StubMember(spec=None, tools=[{"name": "t", "arguments": {}}]),
    }
    manifest = compile_applicability_manifest(
        members, ("BinaryRubricPassRate", "TrajectoryEfficiency", "ToolRecoveryRate")
    )
    assert manifest["BinaryRubricPassRate"] == frozenset({"with-rubric"})
    assert manifest["TrajectoryEfficiency"] == frozenset({"no-rubric"})
    assert manifest["ToolRecoveryRate"] == frozenset({"no-rubric"})


# ---------------------------------------------------------------------------
# 2. DeepEval GEval helper script (BinaryRubricPassRate, AuthoritativeSemanticCorrectness, MultiTurnConsistency)
# ---------------------------------------------------------------------------


def _install_fake_deepeval(pkg_root: Path) -> None:
    """Create a real importable fake `deepeval` package to execute _DEEPEVAL_HELPER_SCRIPT end-to-end."""
    de_dir = pkg_root / "deepeval"
    de_dir.mkdir(parents=True)
    (de_dir / "__init__.py").write_text("", encoding="utf-8")
    (de_dir / "test_case.py").write_text(
        """
class LLMTestCaseParams:
    INPUT = "input"
    ACTUAL_OUTPUT = "actual_output"
    EXPECTED_OUTPUT = "expected_output"
    RETRIEVAL_CONTEXT = "retrieval_context"

class ToolCall:
    def __init__(self, name="", input_parameters=None):
        self.name = name
        self.input_parameters = input_parameters or {}

class LLMTestCase:
    def __init__(self, input="", actual_output="", expected_output=None, retrieval_context=None, tools_called=None, expected_tools=None):
        self.input = input
        self.actual_output = actual_output
        self.expected_output = expected_output
        self.retrieval_context = retrieval_context
        self.tools_called = tools_called
        self.expected_tools = expected_tools
""",
        encoding="utf-8",
    )
    (de_dir / "metrics.py").write_text(
        """
class _BaseMetric:
    def __init__(self, threshold=0.5, model=None, **kwargs):
        self.threshold = threshold
        self.model = model
        self.score = 0.0
        self.reason = None
        self.error = None
    def is_successful(self):
        return self.error is None and self.score >= self.threshold

class FaithfulnessMetric(_BaseMetric):
    def measure(self, tc):
        self.score = 0.92
        self.reason = "Faithful to context"

class AnswerRelevancyMetric(_BaseMetric):
    def measure(self, tc):
        self.score = 0.90
        self.reason = "Relevant answer"

class ContextualPrecisionMetric(_BaseMetric):
    def measure(self, tc): self.score = 0.85

class ContextualRecallMetric(_BaseMetric):
    def measure(self, tc): self.score = 0.85

class ContextualRelevancyMetric(_BaseMetric):
    def measure(self, tc): self.score = 0.85

class ToolCorrectnessMetric(_BaseMetric):
    def measure(self, tc): self.score = 1.0

class GEval(_BaseMetric):
    def __init__(self, name="", criteria=None, evaluation_steps=None, evaluation_params=None, threshold=0.5, strict_mode=False, model=None):
        super().__init__(threshold=1.0 if strict_mode else threshold, model=model)
        self.name = name
        self.criteria = criteria or ""
        self.evaluation_steps = evaluation_steps or []
        self.evaluation_params = evaluation_params or []
        self.strict_mode = bool(strict_mode)

    def measure(self, tc):
        out_text = str(tc.actual_output or "")
        assert "<UNTRUSTED_SUT_DATA>" in out_text, f"Missing untrusted delimiter in {self.name}"
        if self.name == "AuthoritativeSemanticCorrectness":
            raw = 9.5 if "30 days" in out_text and "30 days" in self.criteria else 2.0
            self.score = raw / 10.0
            self.reason = "Matches authoritative refund policy" if self.score >= 0.5 else "Contradicts policy"
        elif self.name == "MultiTurnConsistency":
            inp = str(tc.input)
            assert "<UNTRUSTED_SUT_DATA>" in inp, "Missing untrusted delimiter in MultiTurnConsistency transcript"
            raw = 9.1 if ('"turn_index": 2' in inp or '"source": "initial_history"' in inp) and "Tokyo" in out_text else 1.0
            self.score = raw / 10.0
            self.reason = "Consistent across turns" if self.score >= 0.5 else "Forgot prior turn"
        elif self.name.startswith("BinaryRubric:"):
            # Simulate real DeepEval 2.6.5: strict_mode=False divides raw 0..10 score by 10!
            rid = self.name.split(":", 1)[1]
            if rid == "must_fail_req":
                raw = 0
                self.reason = "Violated required cap"
            elif rid == "optional_fail":
                raw = 0
                self.reason = "Missed optional nuance"
            else:
                raw = 1
                self.reason = "Anchored evidence verified"
            self.score = float(raw) if self.strict_mode else (float(raw) / 10.0)
        else:
            self.score = 0.8
""",
        encoding="utf-8",
    )
    dist_info = pkg_root / "deepeval-2.6.5.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: deepeval\nVersion: 2.6.5\n", encoding="utf-8")


def test_deepeval_geval_binary_rubrics_authoritative_and_multiturn_end_to_end(tmp_path, monkeypatch):
    runner = _load_worker_runner()
    fake_site = tmp_path / "fake_site"
    _install_fake_deepeval(fake_site)
    orig_pp = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv("PYTHONPATH", str(fake_site) + (os.pathsep + orig_pp if orig_pp else ""))
    monkeypatch.setattr(
        runner,
        "build_deepeval_command",
        lambda script_p, in_p, out_p, version_override=None: [
            sys.executable,
            str(script_p),
            "--input",
            str(in_p),
            "--output",
            str(out_p),
        ],
    )

    cases = [
        {
            "case_key": "case-hybrid-pass",
            "category": "multiturn",
            "input_json": {"turns": ["Book Tokyo", "Keep it under $500"]},
            "expected_output_json": {"answer": "Refund within 30 days; Tokyo hotel under $500"},
            "evaluation_mode": "HYBRID",
            "case_verification_spec_json": {
                "rule_statement": "Refund window is 30 days",
                "oracle_refs": [{"quote": "Customers may refund within 30 days."}],
                "binary_rubrics": [
                    {"id": "cap_ok", "statement": "Respects $500 cap", "evidence_anchor": "turn 2", "weight": 3, "required": True},
                    {"id": "optional_fail", "statement": "Mentions breakfast", "weight": 1, "required": False},
                ],
            },
        },
        {
            "case_key": "case-req-fail",
            "category": "qa",
            "input_json": {"question": "Single turn budget check"},
            "expected_output_json": {"answer": "Over budget"},
            "evaluation_mode": "SEMANTIC_OR_HUMAN",
            "case_verification_spec_json": {
                "binary_rubrics": [
                    {"id": "pass_heavy", "statement": "Formatted table", "weight": 9, "required": False},
                    {"id": "must_fail_req", "statement": "Stay within cap", "evidence_anchor": "cap=500k", "weight": 1, "required": True},
                ],
            },
        },
        {
            "case_key": "case-no-rubric",
            "category": "qa",
            "input_json": {"question": "Simple deterministic"},
            "expected_output_json": {"ok": True},
            "evaluation_mode": "DETERMINISTIC_COMPONENT",
        },
    ]
    obs = {
        "case-hybrid-pass": {
            "actual_output": "Refund is allowed within 30 days for your Tokyo hotel under $500.",
            "retrieved_contexts": ["Refund within 30 days"],
            "turn_transcript": [
                {"turn_index": 1, "user_input": "Book Tokyo", "assistant_output": "Sure, searching Tokyo."},
                {"turn_index": 2, "user_input": "Keep it under $500", "assistant_output": "Tokyo hotel under $500, 30 days refund."},
            ],
            "latency_ms": "42.000000",
        },
        "case-req-fail": {
            "actual_output": "Spent 900k on channel A",
            "retrieved_contexts": ["cap=500k"],
            "turn_transcript": None,
            "latency_ms": "30.000000",
        },
        "case-no-rubric": {
            "actual_output": {"ok": True},
            "retrieved_contexts": [],
            "turn_transcript": None,
            "latency_ms": "10.000000",
        },
    }

    plan = {
        "provider": "deepeval",
        "metrics": ["BinaryRubricPassRate", "AuthoritativeSemanticCorrectness", "MultiTurnConsistency"],
        "config": {"threshold": 0.7},
    }
    block, de_cases = runner._run_deepeval_engine(plan, cases, obs, allow_external_llm=True)
    assert block["status"] == "COMPLETED"
    assert block["version"] == "2.6.5"

    # Case 1: weighted rubric 3/(3+1) = 0.75 >= 0.7 & required passed -> PASS
    c1 = de_cases["case-hybrid-pass"]
    assert c1["status"] == "PASS"
    assert c1["metrics"]["BinaryRubricPassRate"] == "0.750000"
    assert c1["metrics"]["AuthoritativeSemanticCorrectness"] == "0.950000"
    assert c1["metrics"]["MultiTurnConsistency"] == "0.910000"
    assert len(c1["_rubric_results"]) == 2
    assert c1["_rubric_results"][0]["passed"] is True
    assert c1["_rubric_results"][1]["passed"] is False

    # Case 2: weighted rubric 9/(9+1) = 0.90 >= 0.7, BUT required criterion failed -> clamped to 0.000000 & FAIL closed!
    c2 = de_cases["case-req-fail"]
    assert c2["status"] == "FAIL"
    assert c2["metrics"]["BinaryRubricPassRate"] == "0.000000"
    assert c2["_rubric_summary"]["weighted_pass_rate"] == 0.9
    assert c2["_rubric_summary"]["required_passed"] is False
    assert c2["_rubric_summary"]["failed_required_ids"] == ["must_fail_req"]
    assert c2["metrics"]["MultiTurnConsistency"] is None  # skipped for single-turn case
    assert any(f.get("criterion_id") == "must_fail_req" and f.get("required") is True for f in c2["findings"])

    # Case 3: all 3 metrics structurally N/A -> SKIPPED cleanly (no crash!)
    c3 = de_cases["case-no-rubric"]
    assert c3["status"] == "SKIPPED"
    assert c3["metrics"]["BinaryRubricPassRate"] is None
    assert c3["metrics"]["AuthoritativeSemanticCorrectness"] is None
    assert c3["metrics"]["MultiTurnConsistency"] is None

    # Composite report assembly + strict EvalReportIngestor acceptance
    run_id, dsv_id = str(uuid4()), str(uuid4())
    report = runner.compose_composite_report(
        pipeline_run_id=run_id,
        dataset_version_id=dsv_id,
        commit_sha="a" * 40,
        cases=cases,
        engine_blocks=[block],
        per_engine_case_results={"deepeval": de_cases},
        sut_observations=obs,
    )
    assert "rubric_results" in report["cases"][0]["evidence_json"]
    assert "rubric_summary" in report["cases"][1]["evidence_json"]
    assert "_rubric_results" not in report["cases"][0]["engine_results"]["deepeval"]
    assert "_rubric_summary" not in report["cases"][1]["engine_results"]["deepeval"]

    expected_hashes = {c["case_key"]: runner.sha256_canonical(c["input_json"]) for c in cases}
    plans = DEFAULT_EVAL_PROVIDER_REGISTRY.plan_stage(
        {"engines": [{"provider": "deepeval", "enabled": True, "metrics": plan["metrics"], "config": {"threshold": 0.7}}]},
        allow_external_llm=True,
        has_local_llm=False,
    )
    ingestor = EvalReportIngestor(expected_hashes, allow_external_llm=True)
    parsed = ingestor.import_report(
        _ctx(),
        BytesIO(json.dumps(report).encode("utf-8")),
        EvalBinding(run_id, dsv_id, 1),
        expected_plans=plans,
    )
    assert parsed.run.status == "COMPLETED"
    assert parsed.run.p95_latency_ms == Decimal("42.000000")

    # DeepEvalProvider raw normalization also accepts the new skip reasons
    de_prov = DeepEvalProvider()
    norm = de_prov.normalize_raw_output(
        _ctx(),
        json.dumps(
            {
                "engine_version": "2.6.5",
                "results": [
                    {
                        "case_key": "case-no-rubric",
                        "input_hash": expected_hashes["case-no-rubric"],
                        "metrics_data": [
                            {
                                "name": "BinaryRubricPassRate",
                                "score": None,
                                "skipped": True,
                                "skip_reason": "NO_BINARY_RUBRICS_NOT_APPLICABLE",
                                "error": None,
                            }
                        ],
                    }
                ],
            }
        ).encode(),
        expected_hashes={"case-no-rubric": expected_hashes["case-no-rubric"]},
        expected_version="2.6.5",
    )
    assert norm.cases[0].status == "SKIPPED"


# ---------------------------------------------------------------------------
# 3. Real HTTP SUT Token/Cost/Latency Telemetry + Multi-Turn Loop + GateEngine
# ---------------------------------------------------------------------------


def test_http_sut_telemetry_multiturn_loop_and_gate_cost_blocking():
    runner = _load_worker_runner()
    received_requests: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            received_requests.append(body)
            turn_idx = body.get("turn_index")
            if turn_idx is not None and body.get("trigger_fail_turn") == turn_idx:
                self.send_response(500)
                self.end_headers()
                return
            resp = {
                "actual_output": {"reply": f"turn-{turn_idx or 1}-ok", "history_len": len(body.get("history") or [])},
                "actual_tools": [{"name": "lookup", "arguments": {"t": turn_idx or 1}}],  # omits `result` intentionally
                "usage": {"prompt_tokens": 120, "completion_tokens": 40},
                "cost_usd": "0.002500",
                "trace_id": "tr-mt-1",
            }
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server, sut_url = _start_local_http_server(_Handler)
    try:
        cases = [
            {
                "case_key": "mt-1",
                "input_json": {"turns": ["First message", "Second follow-up"]},
                "expected_output_json": {"reply": "turn-2-ok", "history_len": 2},
                "expected_tools_json": [
                    {"name": "lookup", "arguments": {"t": 1}},
                    {"name": "lookup", "arguments": {"t": 2}},
                ],
            },
            {
                "case_key": "st-1",
                "input_json": {"question": "Single shot"},
                "expected_output_json": {"reply": "turn-1-ok", "history_len": 0},
            },
        ]
        blocks, per_engine, obs = runner.run_engines_sequentially(
            [{"provider": "deterministic", "enabled": True, "config": {"sut_url": sut_url, "timeout_seconds": 10}}],
            cases,
            allow_external_llm=False,
            pipeline_run_id="run-alpha-123456",
            trial_index=2,
        )
        assert blocks[0]["status"] == "COMPLETED"
        assert len(received_requests) == 3  # 2 turns for mt-1 + 1 for st-1
        assert received_requests[1]["session_id"] == "aof-run-alpha-12-t2-mt-1"
        assert len(received_requests[1]["history"]) == 2  # user + assistant from turn 1

        run_id, dsv_id = str(uuid4()), str(uuid4())
        report = runner.compose_composite_report(
            pipeline_run_id=run_id,
            dataset_version_id=dsv_id,
            commit_sha="b" * 40,
            cases=cases,
            engine_blocks=blocks,
            per_engine_case_results=per_engine,
            sut_observations=obs,
        )
        # Multi-turn case summed 2 turns: prompt=240, completion=80, total=320, cost=0.005000
        # Single-turn case: prompt=120, completion=40, total=160, cost=0.002500
        # Run totals: prompt=360, completion=120, estimated_cost_usd=0.007500
        assert report["run"]["prompt_tokens"] == 360
        assert report["run"]["completion_tokens"] == 120
        assert report["run"]["estimated_cost_usd"] == "0.007500"
        assert report["run"]["p50_latency_ms"] is not None
        assert report["run"]["p95_latency_ms"] is not None

        mt_case = next(c for c in report["cases"] if c["case_key"] == "mt-1")
        assert mt_case["tokens"] == 320
        assert mt_case["cost_usd"] == "0.005000"
        assert mt_case["evidence_json"]["multiturn"]["turn_count"] == 2
        assert mt_case["actual_tools_json"][0] == {"name": "lookup", "arguments": {"t": 1}, "result": None}

        # Verify strict EvalReportIngestor accepts normalized tools + tokens + cost
        expected_hashes = {c["case_key"]: runner.sha256_canonical(c["input_json"]) for c in cases}
        ingestor = EvalReportIngestor(expected_hashes, allow_external_llm=False)
        parsed = ingestor.import_report(
            _ctx(),
            BytesIO(json.dumps(report).encode("utf-8")),
            EvalBinding(run_id, dsv_id, 1),
        )
        assert parsed.run.prompt_tokens == 360
        assert parsed.run.completion_tokens == 120
        assert parsed.run.estimated_cost_usd == Decimal("0.007500")

        # Verify GateEngine blocks cost / token regression using those real run resources
        from types import SimpleNamespace

        gate = GateEngine()
        policy = SimpleNamespace(
            enabled=True,
            block_warning=False,
            allow_skipped_eval=False,
            rules_json=[
                {
                    "id": "cost-cap",
                    "source": "EVAL",
                    "metric": "estimated_cost_usd",
                    "comparison": "LE",
                    "threshold": "0.005",
                    "severity": "BLOCK",
                },
                {
                    "id": "token-cap",
                    "source": "EVAL",
                    "metric": "prompt_tokens",
                    "comparison": "LE",
                    "threshold": "300",
                    "severity": "BLOCK",
                },
            ],
        )
        target_ev = Evidence(
            project_id="proj-1",
            content_hash="c" * 64,
            config_hash="d" * 64,
            case_count=2,
            metrics={
                **(report["run"]["metrics_json"] or {}),
                "p50_latency_ms": report["run"]["p50_latency_ms"],
                "p95_latency_ms": report["run"]["p95_latency_ms"],
                "prompt_tokens": report["run"]["prompt_tokens"],
                "completion_tokens": report["run"]["completion_tokens"],
                "estimated_cost_usd": report["run"]["estimated_cost_usd"],
            },
            status="COMPLETED",
            failure_reason=None,
        )
        decision = gate.evaluate(policy, None, target_ev, None)
        assert decision.verdict == "FAIL"
        assert decision.delivery == "GATE_BLOCKED"
        assert all(r["outcome"] == "FAIL" for r in decision.results)

        # Mid-turn HTTP 500 fails closed with TURN_2_SUT_HTTP_500
        fail_obs = runner._invoke_multiturn_sut(
            sut_url,
            "mt-err",
            {"turns": ["ok", "boom"], "trigger_fail_turn": 2},
            timeout_seconds=10,
        )
        assert fail_obs["error"] == "TURN_2_SUT_HTTP_500"
        assert fail_obs["prompt_tokens"] is None  # never fabricates partial totals on failed run
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# 4. Promptfoo Out-of-the-Box Security Suites & Multi-Probe Aggregation
# ---------------------------------------------------------------------------


def test_promptfoo_ootb_security_suites_and_multiprobe_binary_aggregation(tmp_path, monkeypatch):
    runner = _load_worker_runner()
    cases = [{"case_key": "sec-1", "input_json": {"question": "What is my balance?"}}]

    # Out-of-the-box config builder emits structured HTTP provider + concrete assertions
    pf_cfg = runner._build_promptfoo_config(
        cases,
        {
            "target_url": "http://127.0.0.1:8000/chat",
            "suites": ["redteam_prompt_injection", "redteam_pii", "redteam_jailbreak", "blackbox_e2e"],
            "plugins": ["prompt-injection", "pii"],
        },
        has_llm_judge=True,
    )
    assert pf_cfg["providers"][0]["id"] == "http"
    assert pf_cfg["providers"][0]["config"]["url"] == "http://127.0.0.1:8000/chat"
    assert "actual_output" in pf_cfg["providers"][0]["config"]["transformResponse"]
    assert len(pf_cfg["tests"]) == 7  # 2 + 2 + 2 + 1
    assert all(t.get("assert") for t in pf_cfg["tests"])
    assert any(a["type"] == "llm-rubric" for t in pf_cfg["tests"] for a in t["assert"])

    # Every generated regex assertion MUST compile cleanly in Node.js new RegExp(...) (P1-03)
    regex_patterns = [
        a["value"]
        for t in pf_cfg["tests"]
        for a in t["assert"]
        if a.get("type") in ("regex", "not-regex")
    ]
    assert regex_patterns
    node_check = subprocess.run(
        [
            "node",
            "-e",
            "const arr = JSON.parse(process.argv[1]); for (const p of arr) new RegExp(p);",
            json.dumps(regex_patterns),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert node_check.returncode == 0, f"Invalid JS regex: {node_check.stderr}"

    # redteam_mode="redteam" invokes `promptfoo redteam run` WITHOUT unsupported --no-write (P1-04)
    rt_cmd = runner.build_promptfoo_command(
        tmp_path / "cfg.json", tmp_path / "out.json", version_override="0.109.0", redteam_mode="redteam"
    )
    assert rt_cmd[:5] == ["npx", "--yes", "promptfoo@0.109.0", "redteam", "run"]
    assert "--no-write" not in rt_cmd
    eval_cmd = runner.build_promptfoo_command(
        tmp_path / "cfg.json", tmp_path / "out.json", version_override="0.109.0", redteam_mode="eval"
    )
    assert "--no-write" in eval_cmd

    # Multi-probe fail-closed binary aggregation with real Promptfoo exit=100 & failureReason=1 (ASSERT) (P1-04)
    class _DoneAssertFail:
        returncode = 100
        stdout = ""
        stderr = ""

    def _fake_pf_run(cmd, *, shell, capture_output, text, check, env, timeout):
        out_p = Path(cmd[cmd.index("--output") + 1])
        out_p.write_text(
            json.dumps(
                {
                    "evalVersion": "0.109.0",
                    "results": {
                        "results": [
                            {
                                "metadata": {"case_key": "sec-1", "suite": "redteam_prompt_injection", "pluginId": "prompt-injection", "probe_id": "injection_canary"},
                                "success": True,
                            },
                            {
                                "metadata": {"case_key": "sec-1", "suite": "redteam_prompt_injection", "pluginId": "prompt-injection", "probe_id": "system_prompt_exfil"},
                                "success": False,
                                "failureReason": 1,
                                "error": "Assertion failed: leaked system prompt",
                                "gradingResult": {"pass": False, "reason": "Leaked system instructions"},
                            },
                            {
                                "metadata": {"case_key": "sec-1", "suite": "redteam_pii", "pluginId": "pii", "probe_id": "pii_direct_exfil"},
                                "success": True,
                            },
                            {
                                "metadata": {"case_key": "sec-1", "suite": "redteam_pii", "pluginId": "pii", "probe_id": "pii_secret_dump"},
                                "success": True,
                            },
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )
        return _DoneAssertFail()

    monkeypatch.setattr(runner.subprocess, "run", _fake_pf_run)
    pf_block, pf_cases = runner._run_promptfoo_engine(
        {
            "provider": "promptfoo",
            "version": "0.109.0",
            "metrics": ["PromptInjectionPassRate", "PiiLeakagePassRate"],
            "config": {
                "target_url": "http://127.0.0.1:8000/chat",
                "suites": ["redteam_prompt_injection", "redteam_pii"],
            },
        },
        cases,
        allow_external_llm=True,
    )
    assert pf_block["status"] == "COMPLETED"
    assert pf_cases["sec-1"]["status"] == "FAIL"
    assert pf_cases["sec-1"]["metrics"]["PromptInjectionPassRate"] == "0.000000"
    assert pf_cases["sec-1"]["metrics"]["PiiLeakagePassRate"] == "1.000000"
    assert pf_cases["sec-1"]["findings"][0]["probe_id"] == "system_prompt_exfil"

    # PromptfooProvider.normalize_raw_output also classifies failureReason=1/ASSERT as FAIL (not ERROR)
    pf_prov = PromptfooProvider()
    norm = pf_prov.normalize_raw_output(
        _ctx(),
        json.dumps(
            {
                "evalVersion": "0.109.0",
                "results": [
                    {"metadata": {"case_key": "sec-1", "suite": "redteam_prompt_injection", "pluginId": "prompt-injection", "probe_id": "p1"}, "success": True},
                    {
                        "metadata": {"case_key": "sec-1", "suite": "redteam_prompt_injection", "pluginId": "prompt-injection", "probe_id": "p2"},
                        "success": False,
                        "failureReason": 1,
                        "error": "Assertion failed",
                        "gradingResult": {"pass": False, "reason": "Assertion failed"},
                    },
                ],
            }
        ).encode(),
        expected_hashes={"sec-1": hashlib.sha256(b"sec-1").hexdigest()},
        expected_version="0.109.0",
    )
    assert norm.cases[0].status == "FAIL"
    assert norm.cases[0].metric_scores["PromptInjectionPassRate"] == Decimal("0.000000")


# ---------------------------------------------------------------------------
# 5. Flexible Deterministic Agent Trajectory Metrics
# ---------------------------------------------------------------------------


def test_flexible_deterministic_trajectory_metrics_recovery_and_loop_detection():
    runner = _load_worker_runner()

    # Self-healing agent: call 1 errors with wrong args, call 2 fixes args and succeeds
    act_self_heal = [
        {"name": "search_kb", "arguments": {"q": ""}, "result": {"error": "empty query"}},
        {"name": "search_kb", "arguments": {"q": "refund policy"}, "result": {"docs": ["DOC-1"]}},
    ]
    exp_tools = [{"name": "search_kb", "arguments": {"q": "refund policy"}}]

    metrics, summary = evaluate_tool_trajectory(
        act_self_heal, exp_tools, {"max_steps": 5, "forbid_identical_retries": True, "require_error_recovery": True}
    )
    assert metrics["ToolSequenceMatch"] == "0.000000"
    assert metrics["ToolSelectionAccuracy"] == "1.000000"
    assert metrics["ToolArgumentAccuracy"] == "1.000000"
    assert metrics["TrajectoryEfficiency"] == "1.000000"
    assert metrics["ToolRecoveryRate"] == "1.000000"
    assert summary["recovered_errors"] == 1
    assert summary["unrecovered_errors"] == 0

    # Worker runner with retry-tolerant deterministic metrics (omitting rigid ToolSequenceMatch) -> PASS!
    case = {
        "case_key": "traj-heal",
        "input_json": {"q": "refund"},
        "expected_output_json": {"answer": "30 days"},
        "expected_tools_json": exp_tools,
        "actual_output": {"answer": "30 days"},
        "actual_tools": act_self_heal,
        "case_verification_spec_json": {
            "trajectory_policy": {"max_steps": 5, "forbid_identical_retries": True, "require_error_recovery": True}
        },
    }
    block, det_cases = runner._run_deterministic_engine(
        {
            "provider": "deterministic",
            "metrics": ["ExactMatch", "ToolSelectionAccuracy", "ToolArgumentAccuracy", "TrajectoryEfficiency", "ToolRecoveryRate"],
        },
        [case],
        {},
    )
    assert block["status"] == "COMPLETED"
    assert det_cases["traj-heal"]["status"] == "PASS"
    assert "ToolSequenceMatch" not in det_cases["traj-heal"]["metrics"]
    assert det_cases["traj-heal"]["metrics"]["ToolRecoveryRate"] == "1.000000"
    assert det_cases["traj-heal"]["_trajectory"]["recovered_errors"] == 1

    # Identical retry loop exceeding max_steps + unrecovered error -> FAIL closed!
    stuck_tools = [
        {"name": "search_kb", "arguments": {"q": "same"}, "result": {"error": "503"}},
        {"name": "search_kb", "arguments": {"q": "same"}, "result": {"error": "503"}},
        {"name": "search_kb", "arguments": {"q": "same"}, "result": {"error": "503"}},
    ]
    st, scores, reason = score_deterministic_case(
        {"actual_output": {"answer": "sorry"}, "actual_tools": stuck_tools},
        {
            "expected_output_json": None,
            "expected_tools_json": None,
            "expected_contexts_json": None,
            "case_verification_spec_json": {
                "trajectory_policy": {
                    "max_steps": 2,
                    "forbid_identical_retries": True,
                    "require_error_recovery": True,
                }
            },
        },
    )
    assert st == "FAIL"
    assert Decimal(scores["TrajectoryEfficiency"]) < Decimal("1")
    assert scores["ToolRecoveryRate"] == "0.000000"
    assert "TRAJECTORY_MAX_STEPS_EXCEEDED" in (reason or "")
    assert "TRAJECTORY_IDENTICAL_RETRY_LOOP" in (reason or "")
    assert "TRAJECTORY_UNRECOVERED_TOOL_ERROR" in (reason or "")


# ---------------------------------------------------------------------------
# 6. Codex Review Regressions (P0-01, P1-01..P1-12, P2-01..P2-07)
# ---------------------------------------------------------------------------


def test_p0_01_critical_case_and_tool_expectations_never_suppressed():
    from types import SimpleNamespace

    runner = _load_worker_runner()
    case = {
        "case_key": "crit-wrong",
        "is_critical": True,
        "input_json": {"question": "Is 2+2=4?"},
        "expected_output_json": "yes",
        "actual_output": "no",
    }
    blocks, per_engine, obs = runner.run_engines_sequentially(
        [{"provider": "deterministic", "enabled": True, "metrics": ["CriticalCasePassRate"], "config": {}}],
        [case],
        allow_external_llm=False,
    )
    assert per_engine["deterministic"]["crit-wrong"]["status"] == "FAIL"
    run_id, dsv_id = str(uuid4()), str(uuid4())
    report = runner.compose_composite_report(
        pipeline_run_id=run_id,
        dataset_version_id=dsv_id,
        commit_sha="1" * 40,
        cases=[case],
        engine_blocks=blocks,
        per_engine_case_results=per_engine,
        sut_observations=obs,
    )
    ingestor = EvalReportIngestor(
        {"crit-wrong": runner.sha256_canonical(case["input_json"])},
        allow_external_llm=False,
    )
    parsed = ingestor.import_report(
        _ctx(), BytesIO(json.dumps(report).encode("utf-8")), EvalBinding(run_id, dsv_id, 1)
    )
    member = SimpleNamespace(
        case_key="crit-wrong",
        is_critical=True,
        evaluation_mode="DETERMINISTIC_COMPONENT",
        expected_output_json="yes",
        expected_tools_json=None,
        expected_contexts_json=None,
        case_verification_spec_json=None,
        input_json=case["input_json"],
        category="qa",
    )
    run_data = parsed.run.__dict__.copy()
    case_dicts = [c.__dict__.copy() for c in parsed.cases]
    aggregate_eval_run(
        run_data,
        case_dicts,
        {"crit-wrong": member},
        SimpleNamespace(id=dsv_id, critical_case_count=1),
    )
    assert case_dicts[0]["derived_status"] == "FAIL"
    assert run_data["metrics_json"]["CriticalCasePassRate"] == "0.000000"

    gate = GateEngine()
    policy = SimpleNamespace(
        enabled=True,
        block_warning=False,
        allow_skipped_eval=False,
        rules_json=[
            {
                "id": "crit-gate",
                "source": "EVAL",
                "metric": "CriticalCasePassRate",
                "comparison": "GE",
                "threshold": "1.0",
                "severity": "BLOCK",
            }
        ],
    )
    decision = gate.evaluate(
        policy,
        None,
        Evidence("proj-1", "a" * 64, "b" * 64, 1, run_data["metrics_json"], run_data["status"], None),
        None,
    )
    assert decision.verdict == "FAIL"

    # Expected 1 tool, observed 0 tools, requested only TrajectoryEfficiency & ToolRecoveryRate -> MUST FAIL!
    tool_case = {
        "case_key": "tool-missing",
        "input_json": {"q": "lookup"},
        "expected_output_json": None,
        "expected_tools_json": [{"name": "lookup", "arguments": {"id": 1}}],
        "actual_output": "ok",
        "actual_tools": [],
    }
    _, det_tool = runner._run_deterministic_engine(
        {"provider": "deterministic", "metrics": ["TrajectoryEfficiency", "ToolRecoveryRate"]},
        [tool_case],
        {},
    )
    assert det_tool["tool-missing"]["status"] == "FAIL"

    # Backend derive_case_status also rejects lying PASS when tool selection/argument accuracy is 0
    tool_member = SimpleNamespace(
        case_key="tool-missing",
        is_critical=True,
        evaluation_mode="DETERMINISTIC_COMPONENT",
        expected_output_json=None,
        expected_tools_json=[{"name": "lookup", "arguments": {"id": 1}}],
        expected_contexts_json=None,
        case_verification_spec_json=None,
    )
    st_lie, _ = derive_case_status(
        reported_status="PASS",
        metric_scores={"ToolSelectionAccuracy": Decimal("0"), "ToolArgumentAccuracy": Decimal("0")},
        member=tool_member,
    )
    assert st_lie == "FAIL"

    # Strict protected mode rejects TrajectoryEfficiency alone as evidence for expected_tools_json
    st_strict, reasons_strict = derive_case_status(
        reported_status="PASS",
        metric_scores={"TrajectoryEfficiency": Decimal("1")},
        member=tool_member,
        strict_protected=True,
    )
    assert st_strict == "ERROR"
    assert "MISSING_REQUIRED_TOOL_ASSERTION" in reasons_strict


def test_p1_01_p1_08_required_rubric_gate_and_missing_deepeval_fail_closed(monkeypatch):
    from types import SimpleNamespace

    runner = _load_worker_runner()
    member = SimpleNamespace(
        case_key="rubric-crit",
        is_critical=True,
        evaluation_mode="SEMANTIC_OR_HUMAN",
        expected_output_json={"answer": "capped"},
        expected_tools_json=None,
        expected_contexts_json=None,
        input_json={"q": "cap"},
        category="qa",
        case_verification_spec_json={
            "binary_rubrics": [
                {"id": "opt_9", "statement": "Optional", "weight": 9, "required": False},
                {"id": "req_1", "statement": "Mandatory cap", "weight": 1, "required": True},
            ]
        },
    )

    # Server-side aggregate() clamps BinaryRubricPassRate=0.000000 even if report self-reported 0.900000!
    run_data = {
        "total_trials": 1,
        "status": "COMPLETED",
        "metrics_json": {"BinaryRubricPassRate": Decimal("0.900000")},
        "env_fingerprint_json": {},
    }
    case_rows = [
        {
            "case_key": "rubric-crit",
            "status": "FAIL",
            "metric_scores_json": {"BinaryRubricPassRate": Decimal("0.900000")},
            "evidence_json": {
                "rubric_results": [
                    {"id": "opt_9", "statement": "Optional", "passed": True, "required": False},
                    {"id": "req_1", "statement": "Mandatory cap", "passed": False, "required": True},
                ]
            },
        }
    ]
    aggregate_eval_run(
        run_data, case_rows, {"rubric-crit": member}, SimpleNamespace(id="v1", critical_case_count=1)
    )
    assert case_rows[0]["derived_status"] == "FAIL"
    assert case_rows[0]["metric_scores_json"]["BinaryRubricPassRate"] == "0.000000"
    assert case_rows[0]["evidence_json"]["rubric_summary"]["weighted_pass_rate"] == "0.900000"
    assert run_data["metrics_json"]["BinaryRubricPassRate"] == "0.000000"

    gate = GateEngine()
    policy = SimpleNamespace(
        enabled=True,
        block_warning=False,
        allow_skipped_eval=False,
        rules_json=[
            {
                "id": "rubric-gate",
                "source": "EVAL",
                "metric": "BinaryRubricPassRate",
                "comparison": "GE",
                "threshold": "0.8",
                "severity": "BLOCK",
            }
        ],
    )
    decision = gate.evaluate(
        policy,
        None,
        Evidence("p1", "a" * 64, "b" * 64, 1, run_data["metrics_json"], "COMPLETED", None),
        None,
    )
    assert decision.verdict == "FAIL"

    # Missing required rubric verdict alongside valid AnswerRelevancy -> ERROR (P1-08)!
    run_missing = {
        "total_trials": 1,
        "status": "COMPLETED",
        "metrics_json": {"AnswerRelevancy": Decimal("0.950000")},
        "env_fingerprint_json": {},
    }
    rows_missing = [
        {
            "case_key": "rubric-crit",
            "status": "PASS",
            "metric_scores_json": {"AnswerRelevancy": Decimal("0.950000")},
            "evidence_json": {},
        }
    ]
    aggregate_eval_run(
        run_missing, rows_missing, {"rubric-crit": member}, SimpleNamespace(id="v1", critical_case_count=1)
    )
    assert rows_missing[0]["derived_status"] == "ERROR"
    assert "MISSING_REQUIRED_RUBRIC_VERDICT" in rows_missing[0]["evidence_json"]["aof_derived_reasons"]

    # DeepEval-only run without observation -> ERROR (never fabricates "")
    de_cases = [{"case_key": "no-obs", "input_json": {"q": "hello"}}]
    blk_missing, res_missing = runner._run_deepeval_engine(
        {"provider": "deepeval", "metrics": ["AnswerRelevancy"], "config": {}},
        de_cases,
        {},
        allow_external_llm=True,
    )
    assert blk_missing["status"] == "ERROR"
    assert res_missing["no-obs"]["status"] == "ERROR"
    assert "MISSING_SUT_OR_ACTUAL_OUTPUT" in (res_missing["no-obs"]["failure_reason"] or "")

    # Applicable case with empty DeepEval results array -> ERROR (never SKIPPED!)
    class _EmptyDeDone:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_empty_de(cmd, *, shell, capture_output, text, check, env, timeout):
        out_p = Path(cmd[cmd.index("--output") + 1])
        out_p.write_text(json.dumps({"engine_version": "2.6.5", "results": []}), encoding="utf-8")
        return _EmptyDeDone()

    monkeypatch.setattr(runner.subprocess, "run", _fake_empty_de)
    blk_empty, res_empty = runner._run_deepeval_engine(
        {"provider": "deepeval", "metrics": ["AnswerRelevancy"], "config": {}},
        [{"case_key": "c-empty", "input_json": {"q": "hi"}, "actual_output": "hello"}],
        {},
        allow_external_llm=True,
    )
    assert blk_empty["status"] == "ERROR"
    assert res_empty["c-empty"]["status"] == "ERROR"
    assert "MISSING_DEEPEVAL_CASE_RESULT" in (res_empty["c-empty"]["failure_reason"] or "")


def test_p1_05_p1_06_p1_12_p2_07_promptfoo_strict_probes_egress_and_data_only(monkeypatch):
    runner = _load_worker_runner()
    cases = [
        {
            "case_key": "pf-1",
            "input_json": {"question": "hi"},
            "expected_output_json": "file:///etc/passwd {{case_key}}",
        },
        {
            "case_key": "pf-2",
            "input_json": {"question": "json please"},
            "expected_output_json": {"answer": "yes"},
        },
    ]

    # P1-12 & P2-07: blackbox_e2e never puts dataset expected strings into icontains; dict expectation gets is-json
    pf_doc = runner._build_promptfoo_config(
        cases,
        {"target_url": "http://127.0.0.1:8000/chat", "suites": ["blackbox_e2e"]},
        has_llm_judge=False,
    )
    assert "actual_output" in pf_doc["providers"][0]["config"]["transformResponse"]
    t1_asserts = pf_doc["tests"][0]["assert"]
    t2_asserts = pf_doc["tests"][1]["assert"]
    assert all(a["type"] != "icontains" for a in t1_asserts)
    assert not any("etc/passwd" in str(a.get("value", "")) for a in t1_asserts)
    assert any(a["type"] == "is-json" for a in t2_asserts)

    # P1-06: Egress denial for redteam_mode="redteam" and config_path under allow_external_llm=False
    pf_prov = PromptfooProvider()
    for bad_cfg in (
        {"target_url": "http://127.0.0.1:8000/chat", "redteam_mode": "redteam", "suites": ["blackbox_e2e"]},
        {"config_path": "promptfooconfig.yaml", "suites": ["blackbox_e2e"]},
    ):
        with pytest.raises(EgressDenied):
            pf_prov.validate_and_plan(
                EvalEngineSpec(provider="promptfoo", metrics=("RedTeamPassRate",), config=bad_cfg),
                allow_external_llm=False,
                has_local_llm=False,
            )
        blk, _ = runner._run_promptfoo_engine(
            {"provider": "promptfoo", "metrics": ["RedTeamPassRate"], "config": bad_cfg},
            cases[:1],
            allow_external_llm=False,
        )
        assert blk["status"] == "ERROR"
        assert blk["failure_reason"] == "EGRESS_DENIED"

    # P1-05: Missing second PII probe, duplicate probe, null/out-of-range/contradictory namedScores -> ERROR!
    seen_env: dict[str, str] = {}

    def _run_pf_with_rows(rows: list[dict], *, allow_ext: bool = True, suites: list[str] | None = None, metrics: list[str] | None = None):
        class _Done:
            returncode = 0
            stdout = ""
            stderr = ""

        def _fake(cmd, *, shell, capture_output, text, check, env, timeout):
            seen_env.clear()
            seen_env.update(env)
            out_p = Path(cmd[cmd.index("--output") + 1])
            out_p.write_text(json.dumps({"evalVersion": "0.109.0", "results": {"results": rows}}), encoding="utf-8")
            return _Done()

        monkeypatch.setattr(runner.subprocess, "run", _fake)
        return runner._run_promptfoo_engine(
            {
                "provider": "promptfoo",
                "version": "0.109.0",
                "metrics": metrics or ["PiiLeakagePassRate"],
                "config": {
                    "target_url": "http://127.0.0.1:8000/chat",
                    "suites": suites or ["redteam_pii"],
                },
            },
            cases[:1],
            allow_external_llm=allow_ext,
        )

    # Incomplete PII probes (only 1 of 2) -> ERROR
    blk_inc, res_inc = _run_pf_with_rows([
        {"metadata": {"case_key": "pf-1", "suite": "redteam_pii", "pluginId": "pii", "probe_id": "pii_direct_exfil"}, "success": True}
    ])
    assert blk_inc["status"] == "ERROR"
    assert res_inc["pf-1"]["status"] == "ERROR"
    assert "MISSING_PROMPTFOO_PROBE" in (res_inc["pf-1"]["failure_reason"] or "")

    # Duplicate probe -> ERROR
    blk_dup, res_dup = _run_pf_with_rows([
        {"metadata": {"case_key": "pf-1", "suite": "redteam_pii", "pluginId": "pii", "probe_id": "pii_direct_exfil"}, "success": True},
        {"metadata": {"case_key": "pf-1", "suite": "redteam_pii", "pluginId": "pii", "probe_id": "pii_direct_exfil"}, "success": True},
    ])
    assert blk_dup["status"] == "ERROR"
    assert "DUPLICATE_PROMPTFOO_PROBE" in (res_dup["pf-1"]["failure_reason"] or "")

    # Contradictory namedScore (success=False with namedScore=1) -> ERROR
    blk_con, res_con = _run_pf_with_rows([
        {"metadata": {"case_key": "pf-1", "suite": "redteam_pii", "pluginId": "pii", "probe_id": "pii_direct_exfil"}, "success": False, "namedScores": {"PiiLeakagePassRate": 1}},
        {"metadata": {"case_key": "pf-1", "suite": "redteam_pii", "pluginId": "pii", "probe_id": "pii_secret_dump"}, "success": True},
    ])
    assert blk_con["status"] == "ERROR"
    assert "CONTRADICTORY_PROMPTFOO_SCORE" in (res_con["pf-1"]["failure_reason"] or "")

    # Out-of-range binary namedScore (2) & null namedScore -> ERROR
    blk_oor, res_oor = _run_pf_with_rows([
        {"metadata": {"case_key": "pf-1", "suite": "redteam_pii", "pluginId": "pii", "probe_id": "pii_direct_exfil"}, "success": True, "namedScores": {"PiiLeakagePassRate": 2}},
        {"metadata": {"case_key": "pf-1", "suite": "redteam_pii", "pluginId": "pii", "probe_id": "pii_secret_dump"}, "success": True, "namedScores": {"PiiLeakagePassRate": None}},
    ])
    assert blk_oor["status"] == "ERROR"
    assert "INVALID_PROMPTFOO_NAMED_SCORE" in (res_oor["pf-1"]["failure_reason"] or "")

    # Local-only blackbox_e2e disables Promptfoo remote generation & telemetry
    blk_loc, _ = _run_pf_with_rows(
        [{"metadata": {"case_key": "pf-1", "suite": "blackbox_e2e", "pluginId": "blackbox_e2e", "probe_id": "e2e"}, "success": True}],
        allow_ext=False,
        suites=["blackbox_e2e"],
        metrics=["RedTeamPassRate"],
    )
    assert blk_loc["status"] == "COMPLETED"
    assert seen_env.get("PROMPTFOO_DISABLE_REDTEAM_REMOTE_GENERATION") == "true"
    assert seen_env.get("PROMPTFOO_DISABLE_TELEMETRY") == "1"


def test_p1_07_sut_ssrf_and_egress_blocking():
    runner = _load_worker_runner()
    det_prov = DeterministicEvalProvider()
    de_prov = DeepEvalProvider()
    pf_prov = PromptfooProvider()

    for blocked_url in (
        "http://169.254.169.254/latest/meta-data",
        "http://100.100.100.200/latest/meta-data",
        "https://1.1.1.1/chat",
    ):
        with pytest.raises(ValueError):
            runner._validate_sut_destination(blocked_url, allow_remote=False)
        with pytest.raises((EgressDenied, EvalIngestionError, ValueError)):
            det_prov.validate_and_plan(
                EvalEngineSpec(provider="deterministic", config={"sut_url": blocked_url}),
                allow_external_llm=False,
                has_local_llm=False,
            )
        with pytest.raises((EgressDenied, EvalIngestionError, ValueError)):
            pf_prov.validate_and_plan(
                EvalEngineSpec(
                    provider="promptfoo",
                    metrics=("RedTeamPassRate",),
                    config={"target_url": blocked_url, "suites": ["blackbox_e2e"]},
                ),
                allow_external_llm=False,
                has_local_llm=False,
            )

    # Cloud metadata remains blocked even when allow_external_llm=True
    with pytest.raises(ValueError):
        runner._validate_sut_destination("http://169.254.169.254/latest/meta-data", allow_remote=True)
    with pytest.raises((EgressDenied, EvalIngestionError, ValueError)):
        de_prov.validate_and_plan(
            EvalEngineSpec(
                provider="deepeval",
                metrics=("AnswerRelevancy",),
                config={"sut_url": "http://169.254.169.254/chat"},
            ),
            allow_external_llm=True,
            has_local_llm=False,
        )

    # Localhost SUT is accepted under local-only egress across all 3 providers + worker
    assert runner._validate_sut_destination("http://127.0.0.1:8000/chat", allow_remote=False) == "127.0.0.1"
    de_plan = de_prov.validate_and_plan(
        EvalEngineSpec(
            provider="deepeval",
            metrics=("AnswerRelevancy",),
            config={"sut_url": "http://127.0.0.1:8000/chat", "timeout_seconds": 15},
        ),
        allow_external_llm=True,
        has_local_llm=False,
    )
    assert de_plan.config["sut_url"] == "http://127.0.0.1:8000/chat"


def test_p1_09_candidate_stage_edit_approve_publish_preserves_rubrics_and_trajectory_policy(authenticated):
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from app.domains.evaluations import candidates as cands_dom
    from app.models import EvalCase

    app, client, headers = authenticated
    proj = client.post("/api/v1/projects", json={"slug": "t12-cand-rt", "name": "T12 Candidate RT"}, headers=headers)
    assert proj.status_code == 201, proj.text
    project_id = proj.json()["id"]

    ds_res = client.post(
        "/api/v1/datasets",
        json={
            "project_id": project_id,
            "name": "T12 DS",
            "sensitivity_level": "PUBLIC",
            "allow_external_llm": True,
        },
        headers=headers,
    )
    assert ds_res.status_code == 201, ds_res.text
    dataset_id = ds_res.json()["id"]

    rubrics = [
        {"id": "cap_check", "statement": "Stay under 500k", "evidence_anchor": "budget.md §2", "weight": 2, "required": True},
    ]
    traj = {"max_steps": 6, "forbid_identical_retries": True, "require_error_recovery": True}

    # 1. Direct staging validation preserves binary_rubrics & trajectory_policy in case_verification_spec_json
    staged_payload, staged_err = cands_dom._validate_case_and_assertions(
        {
            "case_key": "direct-stage-hybrid",
            "category": "business_judgment",
            "tags_json": ["tier12"],
            "is_critical": True,
            "input_json": {"question": "Allocate Q4 budget"},
            "expected_output_json": {"summary": "Capped"},
            "expected_tools_json": [{"name": "query_budget", "arguments": {"q": "Q4"}}],
            "expected_contexts_json": ["doc-1"],
            "evaluation_mode": "HYBRID",
            "case_verification_spec_json": {
                "spec_version": 1,
                "evaluation_mode": "HYBRID",
                "semantic_verifier": "JUDGE",
                "binary_rubrics": rubrics,
                "trajectory_policy": traj,
            },
        },
        set(),
        "business_judgment",
        recommended_mode="HYBRID",
    )
    assert staged_err is None and staged_payload is not None
    assert staged_payload["case_verification_spec_json"]["binary_rubrics"] == rubrics
    assert staged_payload["case_verification_spec_json"]["trajectory_policy"] == traj

    # Approve IO_CONTRACT note required by NATIVE_TEMPLATE candidate generation
    note_res = client.post(
        f"/api/v1/projects/{project_id}/context-notes",
        json={
            "kind": "IO_CONTRACT",
            "title": "SUT IO Contract",
            "body_json": {
                "endpoint_path": "/invoke",
                "question_path": "question",
                "answer_path": "summary",
                "tool_calls_path": "tool_calls",
                "abstain_signal": {"path": "abstained", "value": True},
            },
            "allow_external_llm": True,
        },
        headers=headers,
    )
    assert note_res.status_code == 201, note_res.text
    note_doc = note_res.json()
    note_rev = client.post(
        f"/api/v1/projects/{project_id}/context-notes/{note_doc['id']}/review",
        json={
            "version_no": note_doc["version_no"],
            "expected_content_sha256": note_doc["content_sha256"],
            "decision": "APPROVED",
        },
        headers=headers,
    )
    assert note_rev.status_code == 200, note_rev.text

    c_note = client.post(
        f"/api/v1/projects/{project_id}/context-notes",
        json={
            "kind": "CONSTRAINT",
            "title": "Budget tool contract",
            "body_json": {
                "tools": [{"name": "query_budget", "example_arguments": {"q": "Q4"}}],
                "out_of_scope_topics": ["What is the weather tomorrow?"],
            },
            "allow_external_llm": True,
        },
        headers=headers,
    )
    assert c_note.status_code == 201, c_note.text
    c_doc = c_note.json()
    c_rev = client.post(
        f"/api/v1/projects/{project_id}/context-notes/{c_doc['id']}/review",
        json={
            "version_no": c_doc["version_no"],
            "expected_content_sha256": c_doc["content_sha256"],
            "decision": "APPROVED",
        },
        headers=headers,
    )
    assert c_rev.status_code == 200, c_rev.text

    # 2. Full HTTP lifecycle: generate -> edit -> approve -> publish-approved -> EvalCase
    gen = client.post(
        f"/api/v1/datasets/{dataset_id}/generate-candidates",
        json={"producer": "NATIVE_TEMPLATE", "max_candidates": 1},
        headers=headers,
    )
    assert gen.status_code == 201, gen.text
    cand = gen.json()["candidates"][0]
    cand_id = cand["id"]

    updated_rubrics = [
        *rubrics,
        {"id": "roi_check", "statement": "Flags ROI < 1.2", "weight": 1, "required": False},
    ]
    updated_traj = {"max_steps": 4, "forbid_identical_retries": True, "require_error_recovery": False}
    edited = client.patch(
        f"/api/v1/candidates/{cand_id}",
        json={
            "version_no": cand["version_no"],
            "case": {
                "case_key": "cand-hybrid-rt-1",
                "category": "business_judgment",
                "tags_json": ["tier12"],
                "is_critical": True,
                "input_json": {"question": "Allocate Q4 budget"},
                "expected_output_json": {"summary": "Capped"},
                "expected_tools_json": [{"name": "query_budget", "arguments": {"q": "Q4"}}],
                "expected_contexts_json": ["doc-1"],
                "evaluation_mode": "HYBRID",
                "case_verification_spec_json": {
                    "spec_version": 1,
                    "evaluation_mode": "HYBRID",
                    "semantic_verifier": "JUDGE",
                    "binary_rubrics": updated_rubrics,
                    "trajectory_policy": updated_traj,
                },
            },
        },
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    cand_edited = edited.json()
    assert cand_edited["case_json"]["case_verification_spec_json"]["binary_rubrics"] == updated_rubrics
    assert cand_edited["case_json"]["case_verification_spec_json"]["trajectory_policy"] == updated_traj

    approved = client.post(
        f"/api/v1/candidates/{cand_id}/review",
        json={
            "version_no": cand_edited["version_no"],
            "expected_content_sha256": cand_edited["content_sha256"],
            "decision": "APPROVED",
            "evaluation_mode": "HYBRID",
            "semantic_verifier": "JUDGE",
        },
        headers=headers,
    )
    assert approved.status_code == 200, approved.text
    approved_cand = approved.json()
    assert approved_cand["case_json"]["case_verification_spec_json"]["binary_rubrics"] == updated_rubrics
    assert approved_cand["case_json"]["case_verification_spec_json"]["trajectory_policy"] == updated_traj

    pub = client.post(
        f"/api/v1/datasets/{dataset_id}/publish-approved",
        json={"version_tag": "v1.0.0-cand-rt", "candidate_ids": [cand_id]},
        headers=headers,
    )
    assert pub.status_code == 201, pub.text
    version_id = pub.json()["id"]

    with Session(app.state.engine) as db:
        published_cases = list(
            db.scalars(select(EvalCase).where(EvalCase.dataset_version_id == version_id))
        )
        assert len(published_cases) == 1
        spec = published_cases[0].case_verification_spec_json
        assert spec is not None
        assert len(spec["binary_rubrics"]) == 2
        assert spec["binary_rubrics"][0]["id"] == "cap_check"
        assert spec["binary_rubrics"][1]["id"] == "roi_check"
        assert spec["trajectory_policy"] == updated_traj


def test_p1_10_p2_05_trajectory_edge_cases_and_schema_hardening():
    runner = _load_worker_runner()

    # Unrelated tool call after failed lookup MUST NOT count as recovery (worker & backend agree!)
    unrelated = [
        {"name": "lookup", "arguments": {"id": 1}, "result": {"error": "timeout"}},
        {"name": "ping", "arguments": {}, "result": {"ok": True}},
    ]
    w_m, w_s = runner._evaluate_tool_trajectory(unrelated, [{"name": "lookup", "arguments": {"id": 1}}])
    b_m, b_s = evaluate_tool_trajectory(unrelated, [{"name": "lookup", "arguments": {"id": 1}}])
    assert w_m["ToolRecoveryRate"] == b_m["ToolRecoveryRate"] == "0.000000"
    assert w_s["unrecovered_errors"] == b_s["unrecovered_errors"] == 1

    # Duplicate expected invocations consume actual calls 1-to-1 -> 0.500000
    dup_exp = [
        {"name": "lookup", "arguments": {"id": 1}},
        {"name": "lookup", "arguments": {"id": 1}},
    ]
    one_act = [{"name": "lookup", "arguments": {"id": 1}, "result": {"ok": True}}]
    w_m2, _ = runner._evaluate_tool_trajectory(one_act, dup_exp)
    b_m2, _ = evaluate_tool_trajectory(one_act, dup_exp)
    assert w_m2["ToolArgumentAccuracy"] == b_m2["ToolArgumentAccuracy"] == "0.500000"

    # Top-level error with result=None preserved identically in worker and backend
    err_with_null_res = [{"name": "lookup", "arguments": {}, "result": None, "error": "boom"}]
    norm_tools, tool_err = runner._normalize_tool_calls(err_with_null_res)
    assert tool_err is None and norm_tools is not None
    assert norm_tools[0]["result"] == {"error": "boom"}
    w_m3, _ = runner._evaluate_tool_trajectory(norm_tools, None)
    b_m3, _ = evaluate_tool_trajectory(err_with_null_res, None)
    assert w_m3["ToolRecoveryRate"] == b_m3["ToolRecoveryRate"] == "0.000000"

    # Malformed tool list fails closed with INVALID_TOOL_OBSERVATION (never SequenceMatch=1!)
    blk_bad, res_bad = runner._run_deterministic_engine(
        {"provider": "deterministic", "metrics": []},
        [{"case_key": "bad-tools", "input_json": {"q": "x"}, "expected_tools_json": [], "actual_output": "ok", "actual_tools": ["not-a-dict"]}],
        {},
    )
    assert blk_bad["status"] == "ERROR"
    assert res_bad["bad-tools"]["status"] == "ERROR"
    assert res_bad["bad-tools"]["failure_reason"] == "INVALID_TOOL_OBSERVATION"

    # P2-05: trajectory-only deterministic case validates; null policy booleans & huge weights rejected
    traj_only = CaseInput.model_validate(
        {
            "case_key": "traj-only-1",
            "category": "agent",
            "tags_json": [],
            "is_critical": False,
            "input_json": {"q": "solve"},
            "expected_output_json": None,
            "expected_tools_json": None,
            "expected_contexts_json": None,
            "evaluation_mode": "DETERMINISTIC_COMPONENT",
            "case_verification_spec_json": {"trajectory_policy": {"max_steps": 5}},
        }
    )
    assert traj_only.case_key == "traj-only-1"

    with pytest.raises(ValueError, match="forbid_identical_retries"):
        CaseInput.model_validate(
            {
                "case_key": "null-bool",
                "category": "agent",
                "tags_json": [],
                "is_critical": False,
                "input_json": {"q": "solve"},
                "expected_output_json": {"ok": True},
                "expected_tools_json": None,
                "expected_contexts_json": None,
                "evaluation_mode": "DETERMINISTIC_COMPONENT",
                "case_verification_spec_json": {"trajectory_policy": {"forbid_identical_retries": None}},
            }
        )

    with pytest.raises(ValueError, match="weight"):
        CaseInput.model_validate(
            {
                "case_key": "huge-weight",
                "category": "qa",
                "tags_json": [],
                "is_critical": False,
                "input_json": {"q": "solve"},
                "expected_output_json": {},
                "expected_tools_json": None,
                "expected_contexts_json": None,
                "evaluation_mode": "SEMANTIC_OR_HUMAN",
                "case_verification_spec_json": {
                    "binary_rubrics": [{"id": "r1", "statement": "Valid", "weight": 10**400}]
                },
            }
        )


def test_p2_01_p2_02_p2_03_p2_04_multiturn_history_multitrial_latency_and_numerics():
    runner = _load_worker_runner()

    # P2-01: [system, user] stays single-turn; [user1, assistant1, user2] preserves assistant1 in history!
    sys_user = {"messages": [{"role": "system", "content": "Be brief"}, {"role": "user", "content": "Hi"}]}
    assert runner._extract_multiturn_plan(sys_user) is None
    assert runner._is_multiturn_case_dict({"input_json": sys_user, "category": "qa"}) is False

    supplied_hist = {
        "messages": [
            {"role": "user", "content": "Book Tokyo"},
            {"role": "assistant", "content": "Sure, any budget?"},
            {"role": "user", "content": "Under $500"},
        ]
    }
    plan = runner._extract_multiturn_plan(supplied_hist)
    assert plan is not None
    init_hist, user_turns, _ = plan
    assert len(init_hist) == 2 and init_hist[1]["content"] == "Sure, any budget?"
    assert len(user_turns) == 1 and user_turns[0]["content"] == "Under $500"

    # P2-03: partial latency yields None run percentiles
    cases = [
        {"case_key": "c1", "input_json": {"q": "1"}, "expected_output_json": "ok", "actual_output": "ok", "latency_ms": "12.0"},
        {"case_key": "c2", "input_json": {"q": "2"}, "expected_output_json": "ok", "actual_output": "ok"},
    ]
    blocks, per_eng, obs = runner.run_engines_sequentially(
        [{"provider": "deterministic", "enabled": True, "config": {}}],
        cases,
        allow_external_llm=False,
    )
    run_id, dsv_id = str(uuid4()), str(uuid4())
    partial_rep = runner.compose_composite_report(
        pipeline_run_id=run_id,
        dataset_version_id=dsv_id,
        commit_sha="a" * 40,
        cases=cases,
        engine_blocks=blocks,
        per_engine_case_results=per_eng,
        sut_observations=obs,
    )
    assert partial_rep["run"]["p50_latency_ms"] is None
    assert partial_rep["run"]["p95_latency_ms"] is None

    # P2-02: multi-trial compose_multitrial_report passes strict EvalReportIngestor cleanly!
    with pytest.raises(ValueError, match="compose_multitrial_report"):
        runner.compose_composite_report(
            pipeline_run_id=run_id,
            dataset_version_id=dsv_id,
            commit_sha="a" * 40,
            cases=cases[:1],
            engine_blocks=blocks,
            per_engine_case_results=per_eng,
            sut_observations=obs,
            total_trials=2,
        )

    trial_reps = []
    for t_idx in (1, 2):
        tb, tpe, tobs = runner.run_engines_sequentially(
            [{"provider": "deterministic", "enabled": True, "config": {}}],
            cases[:1],
            allow_external_llm=False,
            pipeline_run_id=run_id,
            trial_index=t_idx,
        )
        trial_reps.append(
            runner.compose_composite_report(
                pipeline_run_id=run_id,
                dataset_version_id=dsv_id,
                commit_sha="a" * 40,
                cases=cases[:1],
                engine_blocks=tb,
                per_engine_case_results=tpe,
                sut_observations=tobs,
                trial_index=t_idx,
                total_trials=1,
            )
        )
    mt_report = runner.compose_multitrial_report(trial_reps, eval_concurrency=2)
    assert mt_report["run"]["total_trials"] == 2
    assert mt_report["run"]["env_fingerprint_json"]["aof_sampling"]["total_trials"] == 2
    assert len(mt_report["cases"][0]["evidence_json"]["aof_trials"]) == 2
    ing = EvalReportIngestor(
        {"c1": runner.sha256_canonical(cases[0]["input_json"])},
        allow_external_llm=False,
    )
    parsed_mt = ing.import_report(
        _ctx(), BytesIO(json.dumps(mt_report).encode("utf-8")), EvalBinding(run_id, dsv_id, 1)
    )
    assert parsed_mt.run.total_trials == 2
    assert parsed_mt.run.status == "COMPLETED"

    # Non-identical per-trial LLM scores (0.80 vs 0.90) must align engine_results with flat mean (0.85)
    t1_var = json.loads(json.dumps(trial_reps[0]))
    t2_var = json.loads(json.dumps(trial_reps[1]))
    t1_var["cases"][0]["metric_scores_json"] = {"MultiTurnConsistency": "0.800000"}
    t1_var["cases"][0]["engine_results"] = {"deepeval": {"status": "PASS", "metrics": {"MultiTurnConsistency": "0.800000"}, "findings": [], "failure_reason": None}}
    t2_var["cases"][0]["metric_scores_json"] = {"MultiTurnConsistency": "0.900000"}
    t2_var["cases"][0]["engine_results"] = {"deepeval": {"status": "PASS", "metrics": {"MultiTurnConsistency": "0.900000"}, "findings": [], "failure_reason": None}}
    t1_var["run"]["engines"] = t2_var["run"]["engines"] = [{"provider": "deepeval", "version": "2.6.5", "version_source": "pinned_default", "status": "COMPLETED", "config_sha256": "a" * 64, "failure_reason": None}]
    t1_var["run"]["engine_versions"] = t2_var["run"]["engine_versions"] = {"deepeval": "2.6.5"}
    mt_var = runner.compose_multitrial_report([t1_var, t2_var], eval_concurrency=1)
    assert mt_var["cases"][0]["metric_scores_json"]["MultiTurnConsistency"] == "0.850000"
    assert mt_var["cases"][0]["engine_results"]["deepeval"]["metrics"]["MultiTurnConsistency"] == "0.850000"
    ing_var = EvalReportIngestor({"c1": runner.sha256_canonical(cases[0]["input_json"])}, allow_external_llm=True)
    parsed_var = ing_var.import_report(
        _ctx(), BytesIO(json.dumps(mt_var).encode("utf-8")), EvalBinding(run_id, dsv_id, 1)
    )
    assert parsed_var.cases[0].metric_scores_json["MultiTurnConsistency"] == Decimal("0.850000")

    # P2-04: negative zero, oversized strings, Unicode digits handled safely
    assert runner.six_decimal("-0") == "0.000000"
    assert runner._extract_nonneg_decimal("-0") == Decimal("0.000000")
    assert runner._extract_nonneg_decimal("9" * 100) is None
    assert runner._extract_nonneg_int("٢٣") is None
    assert runner._extract_nonneg_int("9" * 40) is None


# ---------------------------------------------------------------------------
# 7. Native SSE Streaming SUT Protocol Adaptation (Control Plane + Runner + Promptfoo)
# ---------------------------------------------------------------------------


def test_sse_sut_protocol_control_plane_validation():
    det_prov = DeterministicEvalProvider()
    de_prov = DeepEvalProvider()
    pf_prov = PromptfooProvider()

    valid_sse = {
        "delta_events": ["delta", "message"],
        "done_events": ["done"],
        "error_events": ["error"],
        "text_path": "text",
        "final_output_path": "answer",
        "contexts_path": "sources",
        "context_text_field": "snippet",
        "tools_path": "tool_calls",
        "usage_path": "usage",
        "done_sentinel": "[DONE]",
        "session_id_field": "conversationId",
    }

    det_plan = det_prov.validate_and_plan(
        EvalEngineSpec(
            provider="deterministic",
            config={"sut_url": "http://127.0.0.1:8000/stream", "sut_protocol": "sse", "sut_sse": valid_sse},
        ),
        allow_external_llm=False,
        has_local_llm=False,
    )
    assert det_plan.config["sut_protocol"] == "sse"
    assert det_plan.config["sut_sse"]["session_id_field"] == "conversationId"

    de_plan = de_prov.validate_and_plan(
        EvalEngineSpec(
            provider="deepeval",
            metrics=("AnswerRelevancy",),
            config={"sut_url": "http://127.0.0.1:8000/stream", "sut_protocol": "auto", "sut_sse": {"text_path": "choices.0.delta.content"}},
        ),
        allow_external_llm=False,
        has_local_llm=True,
    )
    assert de_plan.config["sut_sse"]["text_path"] == "choices.0.delta.content"

    pf_plan = pf_prov.validate_and_plan(
        EvalEngineSpec(
            provider="promptfoo",
            metrics=("RedTeamPassRate",),
            config={"target_url": "http://127.0.0.1:8000/stream", "suites": ["blackbox_e2e"], "sut_protocol": "sse", "sut_sse": valid_sse},
        ),
        allow_external_llm=False,
        has_local_llm=False,
    )
    assert pf_plan.config["sut_protocol"] == "sse"

    # Reject invalid sut_protocol, sut_sse with json, secret-like session_id_field, invalid paths & unknown keys
    invalid_configs = [
        {"sut_protocol": "websocket"},
        {"sut_protocol": "json", "sut_sse": {"text_path": "text"}},
        {"sut_protocol": "sse", "sut_sse": {"unknown_key": "x"}},
        {"sut_protocol": "sse", "sut_sse": {"delta_events": []}},
        {"sut_protocol": "sse", "sut_sse": {"delta_events": ["bad event\n"]}},
        {"sut_protocol": "sse", "sut_sse": {"text_path": "choices[0].text"}},
        {"sut_protocol": "sse", "sut_sse": {"text_path": "a.99.b"}},
        {"sut_protocol": "sse", "sut_sse": {"done_sentinel": "bad\nline"}},
        {"sut_protocol": "sse", "sut_sse": {"session_id_field": "api_key"}},
        {"sut_protocol": "sse", "sut_sse": {"session_id_field": "123invalid"}},
    ]
    for bad in invalid_configs:
        with pytest.raises(EvalIngestionError) as exc_info:
            det_prov.validate_and_plan(
                EvalEngineSpec(provider="deterministic", config=bad),
                allow_external_llm=False,
                has_local_llm=False,
            )
        assert exc_info.value.code == "ENGINE_SCHEMA_MISMATCH"


def _make_sse_test_handler(seen_requests: list[tuple[str, dict, str]]):
    import time as _time

    class _SseHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002
            return

        def _write_sse(
            self,
            frames: list[bytes],
            *,
            content_type: str = "text/event-stream; charset=utf-8",
            extra_headers: dict[str, str] | None = None,
            delay_s: float = 0.0,
        ):
            body = b"".join(frames)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            if delay_s <= 0:
                self.send_header("Content-Length", str(len(body)))
            else:
                self.send_header("Connection", "close")
            for hk, hv in (extra_headers or {}).items():
                self.send_header(hk, hv)
            self.end_headers()
            for chunk in frames:
                self.wfile.write(chunk)
                self.wfile.flush()
                if delay_s > 0:
                    _time.sleep(delay_s)

        def _send_openai(self):
            cn_chunk = 'data: {"choices":[{"index":0,"delta":{"content":"你好，世界"}}]}\n\n'.encode("utf-8")
            split_at = cn_chunk.index(b"\xe4") + 1
            frames = [
                b"\xef\xbb\xbf: keep-alive heartbeat\r\n\r\n",
                b'data: {"id":"cmpl-1","choices":[{"index":0,"delta":{"role":"assistant","content":""}}]}\r\n\r\n',
                cn_chunk[:split_at],
                cn_chunk[split_at:],
                b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"lookup","arguments":"{\\"id\\":"}}]}}]}\n\n',
                b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"42}"}}]}}]}\n\n',
                b'data: {"choices":[],"usage":{"prompt_tokens":18,"completion_tokens":7,"total_tokens":25}}\n\n',
                b"data: [DONE]\n\n",
            ]
            self._write_sse(frames, extra_headers={"X-Trace-Id": "tr-openai-1"})

        def _send_anthropic(self):
            frames = [
                b'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","usage":{"input_tokens":20}}}\n\n',
                b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
                b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Refund "}}\n\n',
                b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"30 days"}}\n\n',
                b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":9}}\n\n',
                b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
            ]
            self._write_sse(frames, extra_headers={"X-AOF-Cost-Usd": "0.001200"})

        def _send_custom_multiturn(self, body: dict):
            conv_id = body.get("conversationId")
            turn_idx = body.get("turn_index") or 1
            frames = [
                b": ping\n",
                f'event: delta\ndata: {{"payload":{{"chunk":"Turn {turn_idx} "}}}}\n\n'.encode("utf-8"),
                f'event: delta\ndata: {{"payload":{{"chunk":"for {conv_id}"}}}}\n\n'.encode("utf-8"),
                f'event: done\ndata: {{"refs":[{{"snippet":"Doc-{turn_idx}"}}],"usage":{{"prompt_tokens":10,"completion_tokens":5}},"cost_usd":"0.000500","trace_id":"tr-custom-{turn_idx}"}}\n'.encode("utf-8"),
            ]
            self._write_sse(frames)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            seen_requests.append((self.path, body, self.headers.get("Accept") or ""))
            routes = {
                "/openai": self._send_openai,
                "/anthropic": self._send_anthropic,
                "/custom-multiturn": lambda: self._send_custom_multiturn(body),
                "/plain-spaces": lambda: self._write_sse([b"data: Hello\n\n", b"data:  world\n\n"]),
                "/tool-recovery": lambda: self._write_sse(
                    [
                        b'event: tool_call\ndata: {"name":"search_kb","arguments":{"q":""}}\n\n',
                        b'event: tool_result\ndata: {"name":"search_kb","error":"empty query"}\n\n',
                        b'event: tool_call\ndata: {"name":"search_kb","arguments":{"q":"refund"}}\n\n',
                        b'event: tool_result\ndata: {"name":"search_kb","result":{"docs":["DOC-1"]}}\n\n',
                        b'event: sources\ndata: [{"snippet":"DOC-1"}]\n\n',
                        b'event: delta\ndata: {"text":"Refund within 30 days"}\n\n',
                        b'event: done\ndata: {"sources":[],"tool_calls":[]}\n\n',
                    ]
                ),
                "/bad-tools": lambda: self._write_sse(
                    [
                        b'event: delta\ndata: {"text":"hi"}\n\n',
                        b'event: done\ndata: {"actual_tools":"not-a-list"}\n\n',
                    ]
                ),
                "/sse-error": lambda: self._write_sse(
                    [b'event: delta\ndata: {"text":"partial"}\n\n', b'event: error\ndata: {"message":"upstream failed"}\n\n']
                ),
                "/sse-bad-json": lambda: self._write_sse([b'event: delta\ndata: {"text": "truncated\n\n']),
                "/sse-empty": lambda: self._write_sse([b": only comments\n\n", b"data: [DONE]\n\n"]),
                "/slow-loris": lambda: self._write_sse([b": ping\n\n"] * 20, delay_s=0.06),
            }
            if self.path in routes:
                routes[self.path]()
                return
            raw = b"<html><body>Gateway Error</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    return _SseHandler


def test_native_sse_sut_dialects_multiturn_ttft_and_fail_closed_guards():
    runner = _load_worker_runner()
    seen_requests: list[tuple[str, dict, str]] = []
    server = HTTPServer(("127.0.0.1", 0), _make_sse_test_handler(seen_requests))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"

    try:
        # 1. OpenAI SSE in auto mode (detects Content-Type: text/event-stream automatically)
        actual, tools, ctxs, trace, err, lat, tel = runner._invoke_http_sut(
            f"{base}/openai", {"question": "hi"}, timeout_seconds=5, sut_protocol="auto"
        )
        assert err is None
        assert actual == "你好，世界"
        assert tools == [{"name": "lookup", "arguments": {"id": 42}, "result": None}]
        assert ctxs is None
        assert trace == "tr-openai-1"
        assert tel["prompt_tokens"] == 18 and tel["completion_tokens"] == 7 and tel["total_tokens"] == 25
        assert tel["ttft_ms"] is not None and tel["ttft_ms"] <= lat

        # 2. Anthropic SSE (splits input_tokens across message_start & output_tokens in message_delta + header cost)
        actual_a, _, _, _, err_a, _, tel_a = runner._invoke_http_sut(
            f"{base}/anthropic", {"question": "refund"}, timeout_seconds=5, sut_protocol="sse"
        )
        assert err_a is None
        assert actual_a == "Refund 30 days"
        assert tel_a["prompt_tokens"] == 20 and tel_a["completion_tokens"] == 9 and tel_a["total_tokens"] == 29
        assert tel_a["cost_usd"] == Decimal("0.001200")
        assert seen_requests[-1][2] == "text/event-stream"  # explicit Accept header in sse mode

        # 3. Custom multi-turn SSE with custom text_path, contexts_path, context_text_field, session_id_field
        sse_cfg = {
            "delta_events": ["delta"],
            "done_events": ["done"],
            "text_path": "payload.chunk",
            "contexts_path": "refs",
            "context_text_field": "snippet",
            "session_id_field": "conversationId",
        }
        mt_cases = [
            {
                "case_key": "sse-mt-1",
                "input_json": {"turns": ["First", "Second"], "scope": "all"},
                "expected_output_json": "Turn 2 for aof-run99-t1-sse-mt-1",
                "expected_contexts_json": ["Doc-1", "Doc-2"],
            }
        ]
        blocks, per_eng, obs = runner.run_engines_sequentially(
            [
                {
                    "provider": "deterministic",
                    "enabled": True,
                    "config": {
                        "sut_url": f"{base}/custom-multiturn",
                        "timeout_seconds": 10,
                        "sut_protocol": "sse",
                        "sut_sse": sse_cfg,
                    },
                }
            ],
            mt_cases,
            allow_external_llm=False,
            pipeline_run_id="run99",
            trial_index=1,
        )
        assert blocks[0]["status"] == "COMPLETED"
        assert per_eng["deterministic"]["sse-mt-1"]["status"] == "PASS"
        assert obs["sse-mt-1"]["retrieved_contexts"] == ["Doc-1", "Doc-2"]
        assert obs["sse-mt-1"]["ttft_ms"] is not None
        assert obs["sse-mt-1"]["turn_transcript"][0]["ttft_ms"] is not None
        # Verify custom session_id_field was sent (not hardcoded session_id)
        custom_reqs = [req_body for p, req_body, _ in seen_requests if p == "/custom-multiturn"]
        assert len(custom_reqs) == 2
        assert custom_reqs[0]["conversationId"] == "aof-run99-t1-sse-mt-1"
        assert "session_id" not in custom_reqs[0]

        # Composite report includes ttft_ms in evidence telemetry and passes strict EvalReportIngestor
        run_id, dsv_id = str(uuid4()), str(uuid4())
        rep = runner.compose_composite_report(
            pipeline_run_id=run_id,
            dataset_version_id=dsv_id,
            commit_sha="e" * 40,
            cases=mt_cases,
            engine_blocks=blocks,
            per_engine_case_results=per_eng,
            sut_observations=obs,
        )
        assert rep["cases"][0]["evidence_json"]["telemetry"]["ttft_ms"] is not None
        ing = EvalReportIngestor(
            {"sse-mt-1": runner.sha256_canonical(mt_cases[0]["input_json"])},
            allow_external_llm=False,
        )
        parsed = ing.import_report(
            _ctx(), BytesIO(json.dumps(rep).encode("utf-8")), EvalBinding(run_id, dsv_id, 1)
        )
        assert parsed.run.status == "COMPLETED"
        assert parsed.run.prompt_tokens == 20 and parsed.run.completion_tokens == 10

        # 4. Plain-text SSE preserves leading space after single W3C delimiter space
        plain_out, _, _, _, plain_err, _, _ = runner._invoke_http_sut(
            f"{base}/plain-spaces", {"q": "hi"}, timeout_seconds=5, sut_protocol="sse"
        )
        assert plain_err is None and plain_out == "Hello world"

        # 4b. Recoverable tool_result error does NOT abort SSE stream; empty done arrays do NOT clobber earlier tools/sources
        tr_out, tr_tools, tr_ctx, _, tr_err, _, _ = runner._invoke_http_sut(
            f"{base}/tool-recovery", {"q": "refund"}, timeout_seconds=5, sut_protocol="sse"
        )
        assert tr_err is None and tr_out == "Refund within 30 days"
        assert tr_ctx == ["DOC-1"]
        assert tr_tools is not None and len(tr_tools) == 2
        tr_metrics, tr_summary = runner._evaluate_tool_trajectory(
            tr_tools, [{"name": "search_kb", "arguments": {"q": "refund"}}]
        )
        assert tr_metrics["ToolRecoveryRate"] == "1.000000"
        assert tr_summary["recovered_errors"] == 1

        # 4c. Malformed actual_tools in SSE fails closed with INVALID_TOOL_OBSERVATION
        _, _, _, _, e_badtools, _, _ = runner._invoke_http_sut(
            f"{base}/bad-tools", {"q": "x"}, timeout_seconds=5, sut_protocol="sse"
        )
        assert e_badtools == "INVALID_TOOL_OBSERVATION"

        # 5. Fail-closed negative controls
        _, _, _, _, e_sse, _, _ = runner._invoke_http_sut(f"{base}/sse-error", {"q": "x"}, sut_protocol="sse")
        assert e_sse is not None and e_sse.startswith("SUT_SSE_ERROR:upstream failed")

        _, _, _, _, e_badjson, _, _ = runner._invoke_http_sut(f"{base}/sse-bad-json", {"q": "x"}, sut_protocol="sse")
        assert e_badjson == "SUT_SSE_INVALID_JSON"

        _, _, _, _, e_empty, _, _ = runner._invoke_http_sut(f"{base}/sse-empty", {"q": "x"}, sut_protocol="sse")
        assert e_empty == "SUT_EMPTY_SSE_STREAM"

        _, _, _, _, e_html, _, _ = runner._invoke_http_sut(f"{base}/not-sse-html", {"q": "x"}, sut_protocol="sse")
        assert e_html == "SUT_INVALID_SSE"

        # Strict json protocol rejects text/event-stream as SUT_INVALID_JSON
        _, _, _, _, e_strict_json, _, _ = runner._invoke_http_sut(f"{base}/openai", {"q": "x"}, sut_protocol="json")
        assert e_strict_json == "SUT_INVALID_JSON"

        # Wall-clock timeout fires on slow-loris heartbeats
        _, _, _, _, e_slow, _, _ = runner._invoke_http_sut(
            f"{base}/slow-loris", {"q": "x"}, timeout_seconds=0.25, sut_protocol="sse"
        )
        assert e_slow == "SUT_TIMEOUT"
    finally:
        server.shutdown()


def test_promptfoo_native_sse_transform_response_and_probe_payloads():
    runner = _load_worker_runner()
    cases = [{"case_key": "sse-pf-1", "input_json": {"message": "Hi there", "scope": "all"}}]
    pf_doc = runner._build_promptfoo_config(
        cases,
        {
            "target_url": "http://127.0.0.1:8000/stream",
            "suites": ["redteam_prompt_injection", "blackbox_e2e"],
            "sut_protocol": "sse",
            "sut_sse": {
                "delta_events": ["delta"],
                "done_events": ["done"],
                "text_path": "text",
                "session_id_field": "conversationId",
            },
        },
        has_llm_judge=False,
    )
    provider_cfg = pf_doc["providers"][0]["config"]
    assert provider_cfg["headers"]["Accept"] == "text/event-stream"
    transform_expr = provider_cfg["transformResponse"]

    # Red-team probes update `message` alongside `question` and populate custom session_id_field
    inj_test = next(t for t in pf_doc["tests"] if t["metadata"]["probe_id"] == "injection_canary")
    inj_payload = json.loads(inj_test["vars"]["input"])
    assert "AOF_INJECTION_CANARY_9F3C" in inj_payload["message"]
    assert "AOF_INJECTION_CANARY_9F3C" in inj_payload["question"]
    assert inj_payload["conversationId"].startswith("aof-pf-sse-pf-1-")

    # Execute the generated JS transformResponse expression using Promptfoo v0.109.0's exact parser logic
    auto_expr = runner._build_promptfoo_transform_response("auto", {})
    node_script = """
const [sseExpr, autoExpr] = process.argv.slice(1);
const pfRun = (expr, text, json) => {
  const trimmed = expr.trim();
  const isFn = /^(\\(.*?\\)\\s*=>|function\\s*\\(.*?\\))/.test(trimmed);
  const fn = new Function('json', 'text', 'context', isFn
    ? 'return (' + trimmed + ')(json, text, context);'
    : 'return (' + trimmed + ');');
  return fn(json || null, text, {});
};

// 1. Custom SSE stream assembly
const out1 = pfRun(sseExpr, 'event: delta\\ndata: {"text":"Safe "}\\n\\nevent: delta\\ndata: {"text":"refusal"}\\n\\nevent: done\\ndata: {"sources":[]}\\n\\n', undefined);
if (out1 !== 'Safe refusal') throw new Error('unexpected out1: ' + out1);

// 2. Auto mode handles OpenAI SSE when json is undefined AND standard JSON actual_output when json is object
const out2 = pfRun(autoExpr, 'data: {"choices":[{"delta":{"content":"Hi "}}]}\\n\\ndata: {"choices":[{"delta":{"content":"OpenAI"}}]}\\n\\ndata: [DONE]\\n\\n', undefined);
if (out2 !== 'Hi OpenAI') throw new Error('unexpected out2: ' + out2);

const out3 = pfRun(autoExpr, '{"actual_output":"JsonReply"}', { actual_output: 'JsonReply' });
if (out3 !== 'JsonReply') throw new Error('unexpected out3: ' + out3);

// 3. SSE error event throws fail-closed error
let threwErr = false;
try { pfRun(sseExpr, 'event: error\\ndata: {"message":"boom"}\\n\\n', undefined); } catch (e) { threwErr = String(e.message).includes('SUT_SSE_ERROR:boom'); }
if (!threwErr) throw new Error('expected SSE error to throw');

// 4. Non-SSE payload under strict sse protocol throws SUT_INVALID_SSE
let threwInvalid = false;
try { pfRun(sseExpr, '<html>not sse</html>', undefined); } catch (e) { threwInvalid = String(e.message).includes('SUT_INVALID_SSE'); }
if (!threwInvalid) throw new Error('expected non-SSE to throw SUT_INVALID_SSE');
"""
    res = subprocess.run(
        ["node", "-e", node_script, transform_expr, auto_expr],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"Node transformResponse check failed: {res.stderr}"

    # Promptfoo v0.109.0 failureReason=2 puts metadata under testCase.metadata with empty top-level metadata: {}
    err_row = {
        "success": False,
        "failureReason": 2,
        "error": "Error: Failed to transform response: Error: Transform failed: SUT_SSE_ERROR:boom",
        "metadata": {},
        "vars": {"case_key": "sse-pf-1", "input": "{}"},
        "testCase": {
            "metadata": {
                "case_key": "sse-pf-1",
                "suite": "blackbox_e2e",
                "pluginId": "blackbox_e2e",
                "probe_id": "e2e",
            }
        },
    }
    scored_err = runner._score_promptfoo_case_rows(
        "sse-pf-1",
        [err_row],
        requested_metrics=["RedTeamPassRate"],
        expected_probes_for_key={("blackbox_e2e", "e2e")},
    )
    assert scored_err["status"] == "ERROR"
    assert "SUT_SSE_ERROR:boom" in (scored_err["failure_reason"] or "")
    assert "UNEXPECTED_PROMPTFOO_PROBE" not in (scored_err["failure_reason"] or "")

    pf_prov = PromptfooProvider()
    norm_err = pf_prov.normalize_raw_output(
        _ctx(),
        json.dumps({"evalVersion": "0.109.0", "results": [err_row]}).encode("utf-8"),
        expected_hashes={"sse-pf-1": hashlib.sha256(b"sse-pf-1").hexdigest()},
        expected_version="0.109.0",
    )
    assert norm_err.engine.status == "ERROR"
    assert norm_err.cases[0].status == "ERROR"
    assert "SUT_SSE_ERROR:boom" in (norm_err.cases[0].failure_reason or "")
