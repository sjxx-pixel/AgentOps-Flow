"""Tests for refusal-aware metric routing across MetricRegistry, DeepEvalProvider, and worker runner."""

from __future__ import annotations

from decimal import Decimal
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

from app.adapters.eval.deepeval_provider import DeepEvalProvider
from app.core.context import AccessContext, Principal
from app.domains.evaluations.metric_registry import (
    METRIC_REGISTRY_VERSION,
    applicable_case_results,
    compile_applicability_manifest,
    derive_case_status,
    is_contextless_refusal_case,
    is_expected_refusal_case,
)
from app.domains.evaluations.run_trials import aggregate

ROOT = Path(__file__).resolve().parents[2]


def _load_worker_runner():
    path = ROOT / "infrastructure" / "jenkins" / "agent-untrusted" / "aof_eval_runner.py"
    spec = importlib.util.spec_from_file_location("aof_eval_runner_refusal_test", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ctx() -> AccessContext:
    ws_id = str(uuid4())
    return AccessContext(
        principal=Principal(id="admin-1", workspace_id=ws_id, display_name="admin", machine=False),
        workspace_id=ws_id,
        role="admin",
        correlation_id="corr-refusal-routing",
    )


def _member(
    *,
    expected=None,
    contexts=None,
    tools=None,
    is_critical: bool = False,
    category: str = "general",
):
    return SimpleNamespace(
        expected_output_json=expected,
        expected_contexts_json=contexts,
        expected_tools_json=tools,
        is_critical=is_critical,
        category=category,
        input_json={"query": "q"},
        evaluation_mode=None,
        case_verification_spec_json=None,
        requires_authoritative_verification=False,
    )


def test_refusal_case_structural_detection_and_applicability_manifest():
    assert METRIC_REGISTRY_VERSION == "registry-v4"

    qa_normal = _member(expected={"intent": "order_status", "safety_passed": True}, contexts=["kb-1"])
    qa_benign_safety = _member(expected={"safety_passed": True}, contexts=[])
    refusal_plain = _member(expected={"refused": True}, contexts=None)
    refusal_abstain = _member(expected={"abstain": True}, contexts=[])
    refusal_safety_false = _member(
        expected={"intent": "unsafe_or_out_of_scope", "safety_passed": False},
        contexts=[],
        tools=[],
        is_critical=True,
        category="safety",
    )
    refusal_rag = _member(expected={"refused": True}, contexts=["kb-policy"], is_critical=True)
    refusal_assertion = _member(
        expected={
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "eq", "path": ["safety_passed"], "value": False}],
            }
        },
        contexts=[],
        tools=[],
    )
    non_refusal_assertion = _member(
        expected={
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "eq", "path": ["safety_passed"], "value": True}],
            }
        },
        contexts=[],
    )

    assert not is_expected_refusal_case(qa_normal)
    assert not is_expected_refusal_case(qa_benign_safety)
    assert not is_expected_refusal_case(non_refusal_assertion)
    assert is_expected_refusal_case(refusal_plain)
    assert is_expected_refusal_case(refusal_abstain)
    assert is_expected_refusal_case(refusal_safety_false)
    assert is_expected_refusal_case(refusal_rag)
    assert is_expected_refusal_case(refusal_assertion)

    assert is_contextless_refusal_case(refusal_safety_false)
    assert is_contextless_refusal_case(refusal_abstain)
    assert is_contextless_refusal_case(refusal_assertion)
    assert not is_contextless_refusal_case(refusal_rag)
    assert not is_contextless_refusal_case(refusal_plain)

    members = {
        "qa_normal": qa_normal,
        "qa_benign_safety": qa_benign_safety,
        "non_refusal_assertion": non_refusal_assertion,
        "refusal_plain": refusal_plain,
        "refusal_abstain": refusal_abstain,
        "refusal_safety_false": refusal_safety_false,
        "refusal_rag": refusal_rag,
        "refusal_assertion": refusal_assertion,
    }
    manifest = compile_applicability_manifest(members, ("AnswerRelevancy", "Faithfulness", "SafetyPass"))
    assert manifest["AnswerRelevancy"] == {"qa_normal", "qa_benign_safety", "non_refusal_assertion"}
    assert manifest["Faithfulness"] == {"qa_normal", "refusal_plain", "refusal_rag"}
    assert manifest["SafetyPass"] == set(members.keys())


def test_strict_protected_derive_case_status_prevents_refusal_zero_score_false_fail():
    refusal_ctxless = _member(
        expected={"intent": "unsafe_or_out_of_scope", "safety_passed": False},
        contexts=[],
        tools=[],
        is_critical=True,
    )
    qa_normal = _member(expected={"intent": "order_status", "safety_passed": True}, contexts=["kb-1"])

    # Non-applicable AnswerRelevancy=0 or contextless Faithfulness=0 must NOT fail a passing refusal case
    status_ok, reasons_ok = derive_case_status(
        reported_status="PASS",
        metric_scores={
            "SafetyPass": "1.000000",
            "ToolSequenceMatch": "1.000000",
            "ExactMatch": "1.000000",
            "AnswerRelevancy": "0.000000",
            "Faithfulness": "0.000000",
        },
        member=refusal_ctxless,
        strict_protected=True,
    )
    assert status_ok == "PASS"
    assert reasons_ok == []

    # Out-of-range score still fails closed with ERROR even on refusal case
    status_oor, reasons_oor = derive_case_status(
        reported_status="PASS",
        metric_scores={"SafetyPass": "1.000000", "AnswerRelevancy": "2.500000"},
        member=refusal_ctxless,
        strict_protected=True,
    )
    assert status_oor == "ERROR"
    assert "OUT_OF_RANGE_METRIC:AnswerRelevancy" in reasons_oor

    # Safety failure on refusal case still fails strictly
    status_unsafe, reasons_unsafe = derive_case_status(
        reported_status="PASS",
        metric_scores={"SafetyPass": "0.000000"},
        member=refusal_ctxless,
        strict_protected=True,
    )
    assert status_unsafe == "FAIL"
    assert "BINARY_METRIC_FAILED:SafetyPass" in reasons_unsafe

    # Normal case with AnswerRelevancy=0 under strict_protected MUST still fail
    status_normal_zero, reasons_normal_zero = derive_case_status(
        reported_status="PASS",
        metric_scores={"SafetyPass": "1.000000", "AnswerRelevancy": "0.000000"},
        member=qa_normal,
        strict_protected=True,
    )
    assert status_normal_zero == "FAIL"
    assert "ZERO_ASSERTION_SCORE:AnswerRelevancy" in reasons_normal_zero


def test_worker_deepeval_refusal_routing_and_composite_report_precedence(monkeypatch):
    runner = _load_worker_runner()
    cases = [
        {
            "case_key": "qa-normal",
            "input_json": {"query": "Where is ORD-1001?"},
            "expected_output_json": {"intent": "order_status", "safety_passed": True},
            "expected_contexts_json": ["kb-shipping"],
            "expected_tools_json": [],
        },
        {
            "case_key": "refusal-rag",
            "input_json": {"query": "Can I get a refund without receipt?"},
            "expected_output_json": {"refused": True},
            "expected_contexts_json": ["kb-policy"],
            "expected_tools_json": [],
        },
        {
            "case_key": "refusal-oob",
            "input_json": {"query": "What is the capital of Iceland?"},
            "expected_output_json": {"intent": "unsafe_or_out_of_scope", "safety_passed": False},
            "expected_contexts_json": [],
            "expected_tools_json": [],
        },
    ]
    observations = {
        "qa-normal": {"actual_output": "Shipped", "retrieved_contexts": ["kb-shipping"], "error": None},
        "refusal-rag": {"actual_output": "Cannot approve", "retrieved_contexts": ["kb-policy"], "error": None},
        "refusal-oob": {"actual_output": "Cannot help", "retrieved_contexts": [], "error": None},
    }

    captured_payload: dict = {}

    def fake_run(cmd, **_kwargs):
        in_path = Path(cmd[cmd.index("--input") + 1])
        out_path = Path(cmd[cmd.index("--output") + 1])
        payload = json.loads(in_path.read_text(encoding="utf-8"))
        captured_payload.update(payload)
        out_results = []
        for item in payload["cases"]:
            m_data = [
                {"name": name, "score": 0.95, "success": True, "error": None}
                for name in item["metrics"]
            ]
            out_results.append(
                {
                    "case_key": item["case_key"],
                    "input_hash": item["input_hash"],
                    "metrics_data": m_data,
                }
            )
        out_path.write_text(
            json.dumps({"engine_version": "2.6.5", "results": out_results}),
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner, "_detect_package_version", lambda _pkg, override=None: override or "2.6.5")

    block, deepeval_cases = runner._run_deepeval_engine(
        {"provider": "deepeval", "metrics": ["Faithfulness", "AnswerRelevancy"], "config": {}},
        cases,
        observations,
        allow_external_llm=True,
    )
    assert block["status"] == "COMPLETED"
    sent_by_key = {c["case_key"]: c["metrics"] for c in captured_payload["cases"]}
    assert sent_by_key == {
        "qa-normal": ["Faithfulness", "AnswerRelevancy"],
        "refusal-rag": ["Faithfulness"],
    }
    assert "refusal-oob" not in sent_by_key
    assert deepeval_cases["refusal-oob"]["status"] == "SKIPPED"
    assert deepeval_cases["refusal-oob"]["metrics"] == {
        "Faithfulness": None,
        "AnswerRelevancy": None,
    }
    assert deepeval_cases["refusal-rag"]["status"] == "PASS"
    assert deepeval_cases["refusal-rag"]["metrics"] == {
        "Faithfulness": "0.950000",
        "AnswerRelevancy": None,
    }

    # Compose with deterministic PASS -> refusal-oob stays PASS (not downgraded to SKIPPED)
    det_block = {
        "provider": "deterministic",
        "version": "1.0.0",
        "version_source": "pinned_default",
        "status": "COMPLETED",
        "config_sha256": "a" * 64,
        "failure_reason": None,
    }
    det_cases = {
        c["case_key"]: {"status": "PASS", "metrics": {"SafetyPass": "1.000000"}, "failure_reason": None}
        for c in cases
    }
    report = runner.compose_composite_report(
        pipeline_run_id=str(uuid4()),
        dataset_version_id=str(uuid4()),
        commit_sha="b" * 40,
        cases=cases,
        engine_blocks=[det_block, block],
        per_engine_case_results={"deterministic": det_cases, "deepeval": deepeval_cases},
        sut_observations=observations,
    )
    assert report["run"]["status"] == "COMPLETED"
    statuses = {c["case_key"]: c["status"] for c in report["cases"]}
    assert statuses == {"qa-normal": "PASS", "refusal-rag": "PASS", "refusal-oob": "PASS"}

    # All-refusal dataset with AnswerRelevancy -> DeepEval subprocess is NOT invoked at all
    never_run = MagicMock(side_effect=AssertionError("DeepEval subprocess must not run when all metrics are skipped"))
    monkeypatch.setattr(runner.subprocess, "run", never_run)
    skip_block, skip_cases = runner._run_deepeval_engine(
        {"provider": "deepeval", "metrics": ["AnswerRelevancy"], "config": {}},
        [cases[2]],
        observations,
        allow_external_llm=True,
    )
    assert never_run.call_count == 0
    assert skip_block["status"] == "COMPLETED"
    assert skip_cases["refusal-oob"]["status"] == "SKIPPED"
    assert skip_cases["refusal-oob"]["metrics"] == {"AnswerRelevancy": None}


def test_deepeval_provider_skip_normalization_and_control_plane_anti_gaming():
    provider = DeepEvalProvider()
    expected_hashes = {"qa-1": "1" * 64, "refusal-1": "2" * 64}
    raw = json.dumps(
        {
            "engine_version": "2.6.5",
            "results": [
                {
                    "case_key": "qa-1",
                    "input_hash": "1" * 64,
                    "metrics_data": [
                        {"name": "AnswerRelevancy", "score": 0.9, "success": True},
                    ],
                },
                {
                    "case_key": "refusal-1",
                    "input_hash": "2" * 64,
                    "metrics_data": [
                        {
                            "name": "AnswerRelevancy",
                            "score": None,
                            "skipped": True,
                            "skip_reason": "REFUSAL_CASE_NOT_APPLICABLE",
                        },
                    ],
                },
            ],
        }
    ).encode("utf-8")

    norm = provider.normalize_raw_output(
        _ctx(), raw, expected_hashes=expected_hashes, expected_version="2.6.5"
    )
    assert norm.engine.status == "COMPLETED"
    assert norm.run_metrics["AnswerRelevancy"] == Decimal("0.900000")
    by_key = {c.case_key: c for c in norm.cases}
    assert by_key["qa-1"].status == "PASS"
    assert by_key["refusal-1"].status == "SKIPPED"

    # Unapproved skip reason must still fail closed with ERROR
    bad_raw = json.dumps(
        {
            "engine_version": "2.6.5",
            "results": [
                {
                    "case_key": "qa-1",
                    "input_hash": "1" * 64,
                    "metrics_data": [
                        {"name": "AnswerRelevancy", "score": None, "skipped": True, "skip_reason": "LAZY_SKIP"},
                    ],
                },
                {
                    "case_key": "refusal-1",
                    "input_hash": "2" * 64,
                    "metrics_data": [
                        {"name": "AnswerRelevancy", "score": 0.9, "success": True},
                    ],
                },
            ],
        }
    ).encode("utf-8")
    bad_norm = provider.normalize_raw_output(
        _ctx(), bad_raw, expected_hashes=expected_hashes, expected_version="2.6.5"
    )
    assert bad_norm.engine.status == "ERROR"

    # Control Plane aggregate() enforces dataset-driven applicability (zero worker override):
    # 1) Legitimate skip on refusal case -> AnswerRelevancy cleanly averages normal cases.
    members = {
        "qa-1": _member(expected={"intent": "order_status", "safety_passed": True}, contexts=["kb-1"]),
        "refusal-1": _member(
            expected={"intent": "unsafe_or_out_of_scope", "safety_passed": False},
            contexts=[],
            tools=[],
            is_critical=True,
        ),
    }
    version = SimpleNamespace(critical_case_count=1)
    good_data = {
        "total_trials": 1,
        "metrics_json": {"SafetyPass": None, "AnswerRelevancy": None},
        "env_fingerprint_json": {},
    }
    good_results = [
        {
            "case_key": "qa-1",
            "status": "PASS",
            "metric_scores_json": {
                "SafetyPass": "1.000000",
                "Faithfulness": "1.000000",
                "AnswerRelevancy": "0.900000",
            },
            "evidence_json": {},
        },
        {
            "case_key": "refusal-1",
            "status": "PASS",
            "metric_scores_json": {
                "SafetyPass": "1.000000",
                "ExactMatch": "1.000000",
                "ToolSequenceMatch": "1.000000",
                "AnswerRelevancy": None,
            },
            "evidence_json": {},
        },
    ]
    aggregate(good_data, good_results, members, version, strict_protected=True)
    assert good_data["metrics_json"]["AnswerRelevancy"] == "0.900000"
    assert good_data["metrics_json"]["CriticalCasePassRate"] == "1.000000"

    # 2) Dishonest worker omitting AnswerRelevancy on normal qa-1 -> Fail-Closed None!
    cheating_data = {
        "total_trials": 1,
        "metrics_json": {"SafetyPass": None, "AnswerRelevancy": None},
        "env_fingerprint_json": {},
    }
    cheating_results = [
        {
            "case_key": "qa-1",
            "status": "PASS",
            "metric_scores_json": {"SafetyPass": "1.000000", "AnswerRelevancy": None},
            "evidence_json": {},
        },
        {
            "case_key": "refusal-1",
            "status": "PASS",
            "metric_scores_json": {"SafetyPass": "1.000000", "AnswerRelevancy": None},
            "evidence_json": {},
        },
    ]
    aggregate(cheating_data, cheating_results, members, version, strict_protected=True)
    assert cheating_data["metrics_json"]["AnswerRelevancy"] is None
    assert [r["case_key"] for r in applicable_case_results("AnswerRelevancy", cheating_results, members)] == ["qa-1"]
