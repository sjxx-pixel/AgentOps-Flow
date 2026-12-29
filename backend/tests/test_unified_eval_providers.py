"""Comprehensive tests for unified EvalProviders, composite EvalReportIngestor,
Fail-Closed error codes, version override/drift, generator rendering, and worker runner."""

from __future__ import annotations

from decimal import Decimal
import hashlib
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import sys
from uuid import uuid4

import httpx
import pytest

from app.adapters.eval import (
    DEFAULT_EVAL_PROVIDER_REGISTRY,
    DeepEvalProvider,
    DeterministicEvalProvider,
    EgressDenied,
    EvalIngestionError,
    EvalProviderRegistry,
    EvalReportIngestor,
    HttpSUTTarget,
    PINNED_DEEPEVAL_VERSION,
    PINNED_DETERMINISTIC_VERSION,
    PINNED_PROMPTFOO_VERSION,
    PromptfooProvider,
    project_sut_request,
    score_deterministic_case,
)
from app.adapters.generator import (
    DeclarativeJenkinsfileGenerator,
    JenkinsBlueprintSpec,
    TEMPLATE_VERSION,
)
from app.adapters.protocols import EvalBinding
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.schemas.governance import ModelProfile
from app.schemas.projects import SutContract

ROOT = Path(__file__).resolve().parents[2]


def _load_worker_runner():
    path = ROOT / "infrastructure" / "jenkins" / "agent-untrusted" / "aof_eval_runner.py"
    spec = importlib.util.spec_from_file_location("aof_eval_runner_mod", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _ctx() -> AccessContext:
    wid = str(uuid4())
    return AccessContext(Principal(str(uuid4()), wid), wid, "admin", str(uuid4()))


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _composite_report_payload(
    binding: EvalBinding,
    expected_hashes: dict[str, str],
    *,
    engines: list[dict],
    case_engine_results: dict[str, dict[str, dict]],
    case_flat_metrics: dict[str, dict[str, str | None]],
    engine_versions: dict[str, str] | None = None,
    external_trace_id: str | None = None,
) -> bytes:
    cases = []
    for key, ih in expected_hashes.items():
        cases.append(
            {
                "case_key": key,
                "input_hash": ih,
                "status": "PASS",
                "actual_output_artifact_id": None,
                "metric_scores_json": case_flat_metrics[key],
                "actual_tools_json": None,
                "latency_ms": "12.500000",
                "tokens": None,
                "cost_usd": None,
                "failure_reason": None,
                "evidence_json": {"engines": case_engine_results[key]},
                "engine_results": case_engine_results[key],
                "external_trace_id": external_trace_id,
            }
        )
    run = {
        "pipeline_run_id": binding.pipeline_run_id,
        "commit_sha": "a" * 40,
        "dataset_version_id": binding.dataset_version_id,
        "prompt_version": None,
        "evaluator_type": "+".join(e["provider"] for e in engines),
        "evaluator_version": engines[0]["version"],
        "eval_config_hash": "b" * 64,
        "model_config_json": None,
        "env_fingerprint_json": {"aof_engines": engines},
        "engines": engines,
        "engine_versions": (
            engine_versions
            if engine_versions is not None
            else {e["provider"]: e["version"] for e in engines}
        ),
        "trial_index": binding.trial_index,
        "total_trials": 1,
        "metrics_json": {"ExactMatch": "1.000000", "Faithfulness": "0.900000", "PromptInjectionPassRate": "1.000000"},
        "p50_latency_ms": "12.500000",
        "p95_latency_ms": "12.500000",
        "prompt_tokens": None,
        "completion_tokens": None,
        "estimated_cost_usd": None,
        "status": "COMPLETED",
        "failure_reason": None,
    }
    return json.dumps({"schema_version": 1, "run": run, "cases": cases}).encode("utf-8")


# ---------------------------------------------------------------------------
# 1. Provider planning, version override, egress, and normalization
# ---------------------------------------------------------------------------


def test_registry_planning_pinned_and_override():
    reg = EvalProviderRegistry()
    assert reg.pinned_versions() == {
        "deterministic": PINNED_DETERMINISTIC_VERSION,
        "deepeval": PINNED_DEEPEVAL_VERSION,
        "promptfoo": PINNED_PROMPTFOO_VERSION,
    }

    # Default offline stage -> deterministic only (zero LLM)
    plans = reg.plan_stage({}, allow_external_llm=False, has_local_llm=False)
    assert len(plans) == 1
    assert plans[0].provider == "deterministic"
    assert plans[0].resolved_version == PINNED_DETERMINISTIC_VERSION
    assert plans[0].version_source == "pinned_default"
    assert plans[0].requires_llm is False

    # Multi-engine plan with explicit semver overrides
    stage = {
        "engines": [
            {"provider": "deterministic", "enabled": True, "metrics": ["ExactMatch", "StructuredAssertionPass"]},
            {"provider": "deepeval", "enabled": True, "version": "2.7.1", "metrics": ["Faithfulness", "ToolCorrectness"]},
            {
                "provider": "promptfoo",
                "enabled": True,
                "version": "0.110.2",
                "metrics": ["PromptInjectionPassRate", "PiiLeakagePassRate"],
                "config": {"suites": ["redteam_prompt_injection", "redteam_pii"], "plugins": ["prompt-injection", "pii"]},
            },
        ]
    }
    composed = reg.plan_stage(stage, allow_external_llm=True, has_local_llm=False)
    assert [p.provider for p in composed] == ["deterministic", "deepeval", "promptfoo"]
    assert composed[1].requested_version == "2.7.1"
    assert composed[1].version_source == "user_override"
    assert composed[2].requested_version == "0.110.2"
    assert composed[2].requires_llm is True

    # Invalid semver override is rejected
    with pytest.raises(ValueError):
        reg.plan_stage(
            {"engines": [{"provider": "deepeval", "enabled": True, "version": "2.7.1;rm -rf /"}]},
            allow_external_llm=True,
            has_local_llm=False,
        )


def test_provider_egress_denied_and_local_llm_allowed():
    reg = DEFAULT_EVAL_PROVIDER_REGISTRY
    # DeepEval requires LLM -> blocked when external=False and local=False
    with pytest.raises(EgressDenied) as exc_info:
        reg.plan_stage(
            {"engines": [{"provider": "deepeval", "enabled": True, "metrics": ["Faithfulness"]}]},
            allow_external_llm=False,
            has_local_llm=False,
        )
    assert exc_info.value.code == "EGRESS_DENIED"

    # DeepEval permitted with local LLM even when external=False
    local_plan = reg.plan_stage(
        {"engines": [{"provider": "deepeval", "enabled": True, "metrics": ["Faithfulness"]}]},
        allow_external_llm=False,
        has_local_llm=True,
    )
    assert local_plan[0].provider == "deepeval"

    # Promptfoo blackbox without judge runs offline; redteam suite requires LLM
    offline_pf = reg.plan_stage(
        {
            "engines": [
                {
                    "provider": "promptfoo",
                    "enabled": True,
                    "metrics": ["RedTeamPassRate"],
                    "config": {"suites": ["blackbox_e2e"]},
                }
            ]
        },
        allow_external_llm=False,
        has_local_llm=False,
    )
    assert offline_pf[0].requires_llm is False

    with pytest.raises(EgressDenied) as pf_exc:
        reg.plan_stage(
            {
                "engines": [
                    {
                        "provider": "promptfoo",
                        "enabled": True,
                        "metrics": ["JailbreakPassRate"],
                        "config": {"suites": ["redteam_jailbreak"]},
                    }
                ]
            },
            allow_external_llm=False,
            has_local_llm=False,
        )
    assert pf_exc.value.code == "EGRESS_DENIED"


def test_provider_raw_output_normalization_and_version_drift():
    ctx = _ctx()
    hashes = {"c1": _hash("c1")}

    # Deterministic
    det = DeterministicEvalProvider()
    det_raw = json.dumps(
        {
            "engine_version": "1.0.0",
            "cases": [{"case_key": "c1", "input_hash": hashes["c1"], "status": "PASS", "metrics": {"ExactMatch": "1.000000"}}],
        }
    ).encode()
    det_out = det.normalize_raw_output(ctx, det_raw, expected_hashes=hashes, expected_version="1.0.0")
    assert det_out.engine.status == "COMPLETED"
    assert det_out.run_metrics["ExactMatch"] == Decimal("1.000000")

    # DeepEval preserves ContextualRecall without silently rewriting to ContextRecall
    de = DeepEvalProvider()
    de_raw = json.dumps(
        {
            "engine_version": "2.7.1",
            "results": [
                {
                    "case_key": "c1",
                    "input_hash": hashes["c1"],
                    "metrics_data": [
                        {"name": "Faithfulness", "score": 0.92, "success": True},
                        {"name": "Contextual Recall", "score": 0.85, "success": True},
                    ],
                }
            ],
        }
    ).encode()
    de_out = de.normalize_raw_output(ctx, de_raw, expected_hashes=hashes, expected_version="2.7.1")
    assert de_out.engine.version == "2.7.1"
    assert de_out.run_metrics["ContextualRecall"] == Decimal("0.850000")

    with pytest.raises(EvalIngestionError) as drift_exc:
        de.normalize_raw_output(ctx, de_raw, expected_hashes=hashes, expected_version="2.6.5")
    assert drift_exc.value.code == "ENGINE_VERSION_MISMATCH"

    # Promptfoo
    pf = PromptfooProvider()
    pf_raw = json.dumps(
        {
            "evalVersion": "0.109.0",
            "results": {
                "results": [
                    {
                        "metadata": {"case_key": "c1", "pluginId": "prompt-injection", "trace_id": "tr-123"},
                        "success": False,
                        "gradingResult": {"reason": "Injected instruction followed"},
                    }
                ]
            },
        }
    ).encode()
    pf_out = pf.normalize_raw_output(ctx, pf_raw, expected_hashes=hashes, expected_version="0.109.0")
    assert pf_out.cases[0].status == "FAIL"
    assert pf_out.cases[0].metric_scores["PromptInjectionPassRate"] == Decimal("0.000000")
    assert pf_out.cases[0].external_trace_id == "tr-123"
    assert pf_out.cases[0].findings[0]["category"] == "prompt-injection"

    # Malformed Promptfoo schema -> ENGINE_SCHEMA_MISMATCH
    with pytest.raises(EvalIngestionError) as bad_schema:
        pf.normalize_raw_output(ctx, b'{"evalVersion": "0.109.0"}', expected_hashes=hashes, expected_version=None)
    assert bad_schema.value.code == "ENGINE_SCHEMA_MISMATCH"


# ---------------------------------------------------------------------------
# 2. Composite EvalReportIngestor + all 5 Fail-Closed error codes + Legacy v1
# ---------------------------------------------------------------------------


def test_composite_ingestor_happy_path_and_all_fail_closed_codes():
    ctx = _ctx()
    binding = EvalBinding(str(uuid4()), str(uuid4()), 1)
    hashes = {"c1": _hash("c1")}
    reg = DEFAULT_EVAL_PROVIDER_REGISTRY

    plans = reg.plan_stage(
        {
            "engines": [
                {"provider": "deterministic", "enabled": True, "metrics": ["ExactMatch"]},
                {"provider": "deepeval", "enabled": True, "version": "2.7.0", "metrics": ["Faithfulness"]},
                {"provider": "promptfoo", "enabled": True, "version": "0.109.0", "metrics": ["PromptInjectionPassRate"]},
            ]
        },
        allow_external_llm=True,
        has_local_llm=False,
    )
    engine_blocks = [
        {
            "provider": p.provider,
            "version": p.resolved_version,
            "version_source": p.version_source,
            "status": "COMPLETED",
            "config_sha256": p.config_sha256,
            "failure_reason": None,
        }
        for p in plans
    ]
    case_eng = {
        "c1": {
            "deterministic": {"status": "PASS", "metrics": {"ExactMatch": "1.000000"}},
            "deepeval": {"status": "PASS", "metrics": {"Faithfulness": "0.900000"}},
            "promptfoo": {"status": "PASS", "metrics": {"PromptInjectionPassRate": "1.000000"}},
        }
    }
    flat = {"c1": {"ExactMatch": "1.000000", "Faithfulness": "0.900000", "PromptInjectionPassRate": "1.000000"}}
    raw = _composite_report_payload(
        binding, hashes, engines=engine_blocks, case_engine_results=case_eng, case_flat_metrics=flat, external_trace_id="trace_abc.1"
    )

    ingestor = EvalReportIngestor(hashes, allow_external_llm=True)
    report = ingestor.import_report(ctx, BytesIO(raw), binding, expected_plans=plans)
    assert report.run.engine_versions == {"deterministic": "1.0.0", "deepeval": "2.7.0", "promptfoo": "0.109.0"}
    assert len(report.run.engines) == 3
    assert report.cases[0].external_trace_id == "trace_abc.1"
    assert set(report.cases[0].engine_results or {}) == {"deterministic", "deepeval", "promptfoo"}

    # (1) MISSING_ENGINE_REPORT: drop promptfoo block
    missing_raw = _composite_report_payload(
        binding, hashes, engines=engine_blocks[:2], case_engine_results=case_eng, case_flat_metrics=flat
    )
    with pytest.raises(EvalIngestionError) as e_missing:
        ingestor.import_report(ctx, BytesIO(missing_raw), binding, expected_plans=plans)
    assert e_missing.value.code == "MISSING_ENGINE_REPORT"

    # (2) ENGINE_VERSION_MISMATCH: worker reported deepeval 2.6.5 instead of requested 2.7.0
    drifted_blocks = [
        {**b, "version": "2.6.5"} if b["provider"] == "deepeval" else b for b in engine_blocks
    ]
    drifted_raw = _composite_report_payload(
        binding, hashes, engines=drifted_blocks, case_engine_results=case_eng, case_flat_metrics=flat
    )
    with pytest.raises(EvalIngestionError) as e_ver:
        ingestor.import_report(ctx, BytesIO(drifted_raw), binding, expected_plans=plans)
    assert e_ver.value.code == "ENGINE_VERSION_MISMATCH"

    # (3) METRIC_OWNERSHIP_CONFLICT: two engines claim ExactMatch
    conflict_eng = {
        "c1": {
            "deterministic": {"status": "PASS", "metrics": {"ExactMatch": "1.000000"}},
            "deepeval": {"status": "PASS", "metrics": {"ExactMatch": "1.000000", "Faithfulness": "0.900000"}},
            "promptfoo": {"status": "PASS", "metrics": {"PromptInjectionPassRate": "1.000000"}},
        }
    }
    conflict_raw = _composite_report_payload(
        binding, hashes, engines=engine_blocks, case_engine_results=conflict_eng, case_flat_metrics=flat
    )
    with pytest.raises(EvalIngestionError) as e_conflict:
        ingestor.import_report(ctx, BytesIO(conflict_raw), binding, expected_plans=plans)
    assert e_conflict.value.code == "METRIC_OWNERSHIP_CONFLICT"

    # (4) ENGINE_SCHEMA_MISMATCH: invalid engine block status/semver
    bad_blocks = [{**engine_blocks[0], "version": "not-semver"}, *engine_blocks[1:]]
    bad_raw = _composite_report_payload(
        binding, hashes, engines=bad_blocks, case_engine_results=case_eng, case_flat_metrics=flat
    )
    with pytest.raises(EvalIngestionError) as e_schema:
        ingestor.import_report(ctx, BytesIO(bad_raw), binding, expected_plans=plans)
    assert e_schema.value.code == "ENGINE_SCHEMA_MISMATCH"

    # (5) EGRESS_DENIED: LLM plan ingested with allow_external_llm=False and no local profile
    offline_ingestor = EvalReportIngestor(hashes, allow_external_llm=False, profiles={})
    with pytest.raises(EgressDenied) as e_egress:
        offline_ingestor.import_report(ctx, BytesIO(raw), binding, expected_plans=plans)
    assert e_egress.value.code == "EGRESS_DENIED"

    # (5b) Direct composite import (expected_plans=()) with deepeval still enforces EGRESS_DENIED
    with pytest.raises(EgressDenied) as e_direct_egress:
        offline_ingestor.import_report(ctx, BytesIO(raw), binding, expected_plans=())
    assert e_direct_egress.value.code == "EGRESS_DENIED"

    # (2b) Track 1 pinned-default plan (requested_version=None) still rejects spoofed version
    pinned_plans = reg.plan_stage(
        {"engines": [{"provider": "deepeval", "enabled": True, "metrics": ["Faithfulness"]}]},
        allow_external_llm=True,
        has_local_llm=False,
    )
    spoofed_pinned = _composite_report_payload(
        binding,
        hashes,
        engines=[
            {
                "provider": "deepeval",
                "version": "9.9.9",
                "version_source": "pinned_default",
                "status": "COMPLETED",
                "config_sha256": pinned_plans[0].config_sha256,
                "failure_reason": None,
            }
        ],
        case_engine_results={"c1": {"deepeval": {"status": "PASS", "metrics": {"Faithfulness": "0.900000"}}}},
        case_flat_metrics={"c1": {"Faithfulness": "0.900000"}},
    )
    with pytest.raises(EvalIngestionError) as e_pinned_drift:
        ingestor.import_report(ctx, BytesIO(spoofed_pinned), binding, expected_plans=pinned_plans)
    assert e_pinned_drift.value.code == "ENGINE_VERSION_MISMATCH"

    # (4b) Extra unexpected provider in case engine_results OR missing flat metric -> ENGINE_SCHEMA_MISMATCH
    extra_case_eng = {
        "c1": {
            "deterministic": {"status": "PASS", "metrics": {"ExactMatch": "1.000000"}},
            "deepeval": {"status": "PASS", "metrics": {"Faithfulness": "0.900000"}},
        }
    }
    det_only_plan = reg.plan_stage(
        {"engines": [{"provider": "deterministic", "enabled": True, "metrics": ["ExactMatch"]}]},
        allow_external_llm=True,
        has_local_llm=False,
    )
    extra_raw = _composite_report_payload(
        binding,
        hashes,
        engines=[engine_blocks[0]],
        case_engine_results=extra_case_eng,
        case_flat_metrics={"c1": {"ExactMatch": "1.000000", "Faithfulness": "0.900000"}},
    )
    with pytest.raises(EvalIngestionError) as e_extra:
        ingestor.import_report(ctx, BytesIO(extra_raw), binding, expected_plans=det_only_plan)
    assert e_extra.value.code == "ENGINE_SCHEMA_MISMATCH"

    missing_flat_raw = _composite_report_payload(
        binding,
        hashes,
        engines=engine_blocks,
        case_engine_results=case_eng,
        case_flat_metrics={"c1": {"ExactMatch": "1.000000"}},
    )
    with pytest.raises(EvalIngestionError) as e_missing_flat:
        ingestor.import_report(ctx, BytesIO(missing_flat_raw), binding, expected_plans=plans)
    assert e_missing_flat.value.code == "ENGINE_SCHEMA_MISMATCH"

    # Allowed when a local LLM profile is registered
    local_prof = ModelProfile(
        id="local", name="Ollama", vendor="ollama", protocol="openai_compatible",
        endpoint="http://127.0.0.1:11434/v1", model="qwen2.5", is_local=True,
    )
    local_ingestor = EvalReportIngestor(hashes, allow_external_llm=False, profiles={"local": local_prof})
    ok_local = local_ingestor.import_report(ctx, BytesIO(raw), binding, expected_plans=plans)
    assert ok_local.run.status == "COMPLETED"

    # Promptfoo with plugins requires LLM egress even without redteam_* suite
    with pytest.raises(EgressDenied) as e_pf_plugins:
        reg.plan_stage(
            {"engines": [{"provider": "promptfoo", "enabled": True, "config": {"plugins": ["pii"]}}]},
            allow_external_llm=False,
            has_local_llm=False,
        )
    assert e_pf_plugins.value.code == "EGRESS_DENIED"


def test_legacy_wire_v1_single_engine_backwards_compatibility():
    ctx = _ctx()
    binding = EvalBinding(str(uuid4()), str(uuid4()), 1)
    hashes = {"order-1": _hash("order-1")}
    legacy_payload = {
        "schema_version": 1,
        "run": {
            "pipeline_run_id": binding.pipeline_run_id,
            "commit_sha": "c" * 40,
            "dataset_version_id": binding.dataset_version_id,
            "prompt_version": None,
            "evaluator_type": "order-support-deterministic",
            "evaluator_version": "1.0.0",
            "eval_config_hash": "d" * 64,
            "model_config_json": {"mode": "mock"},
            "env_fingerprint_json": None,
            "trial_index": 1,
            "total_trials": 1,
            "metrics_json": {"ExactMatch": "1.000000"},
            "p50_latency_ms": None,
            "p95_latency_ms": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "estimated_cost_usd": None,
            "status": "COMPLETED",
            "failure_reason": None,
        },
        "cases": [
            {
                "case_key": "order-1",
                "input_hash": hashes["order-1"],
                "status": "PASS",
                "actual_output_artifact_id": None,
                "metric_scores_json": {"ExactMatch": "1.000000"},
                "actual_tools_json": [],
                "latency_ms": None,
                "tokens": None,
                "cost_usd": None,
                "failure_reason": None,
                "evidence_json": {"actual_intent": "refund"},
            }
        ],
    }
    ingestor = EvalReportIngestor(hashes, allow_external_llm=False)
    report = ingestor.import_report(ctx, BytesIO(json.dumps(legacy_payload).encode()), binding)
    assert report.run.engines == ()
    assert report.run.engine_versions == {"order-support-deterministic": "1.0.0"}
    assert report.cases[0].engine_results is None
    assert report.cases[0].external_trace_id is None


# ---------------------------------------------------------------------------
# 3. Deterministic HTTP-SUT & $aof_assertions scoring extracted from protected_runner
# ---------------------------------------------------------------------------


def test_deterministic_sut_projection_http_and_assertions():
    contract = SutContract(
        endpoint_path="/ask",
        question_path="question",
        answer_path="answer",
        fixed_fields={"locale": "en-US"},
    )
    projected = project_sut_request(
        {
            "case_key": "k1",
            "input_hash": "0" * 64,
            "input_json": {"question": "What color?"},
            "expected_output_json": {"answer": "secret"},
        },
        contract,
    )
    assert projected == {"question": "What color?", "locale": "en-US"}
    assert "case_key" not in projected and "expected_output_json" not in projected

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/ask"
        return httpx.Response(200, json={"answer": "blue", "sources": ["DOC-1"]})

    sut = HttpSUTTarget("http://127.0.0.1:9999", sut_contract=contract, transport=httpx.MockTransport(handler))
    resp = sut.invoke({"case_key": "k1", "input_hash": "0" * 64, "input_json": {"question": "What color?"}})
    assert resp.error is None and resp.parsed == {"answer": "blue", "sources": ["DOC-1"]}

    status, scores, reason = score_deterministic_case(
        {"actual_output": resp.parsed, "retrieved_contexts": ["DOC-1"]},
        {
            "expected_output_json": {
                "$aof_assertions": {
                    "version": 1,
                    "all": [
                        {"op": "eq", "path": ["answer"], "value": "blue"},
                        {"op": "set_eq", "path": ["sources"], "values": ["DOC-1"]},
                    ],
                }
            },
            "expected_contexts_json": ["DOC-1"],
        },
    )
    assert status == "PASS" and reason is None
    assert scores["StructuredAssertionPass"] == "1.000000"
    assert scores["SourceAttributionAccuracy"] == "1.000000"


# ---------------------------------------------------------------------------
# 4. Generator rendering & worker aof_eval_runner.py sequential execution
# ---------------------------------------------------------------------------


def test_generator_renders_unified_runner_and_keeps_legacy_script_override():
    gen = DeclarativeJenkinsfileGenerator()
    ctx = _ctx()
    dsv_id = str(uuid4())
    stack = {"languages": ["Python"], "frameworks": [], "package_managers": ["pip"], "test_runners": ["Pytest"]}

    # Unified engines plan -> single eval stage invoking /opt/aof/aof_eval_runner.py
    spec = JenkinsBlueprintSpec(
        stages=(
            {"key": "checkout", "enabled": True, "parameters": {}},
            {
                "key": "eval",
                "enabled": True,
                "parameters": {
                    "dataset_version_id": dsv_id,
                    "engines": [
                        {"provider": "deterministic", "enabled": True, "metrics": ["ExactMatch"]},
                        {"provider": "promptfoo", "enabled": True, "version": "0.109.0", "metrics": ["PromptInjectionPassRate"]},
                    ],
                },
            },
        ),
        jenkinsfile_mode="GENERATED",
        template_revision=TEMPLATE_VERSION,
        repository_url="file:///mnt/demo-repos/demo",
        stack=stack,
        commit_sha="a" * 40,
        existing_jenkinsfile=None,
    )
    rendered = gen.render(ctx, spec)
    assert "/opt/aof/aof_eval_runner.py" in rendered.text
    assert "/opt/aof/aof_eval_runner.py --fetch-inputs-only" in rendered.text
    assert "AOF_EVAL_ENGINES_PLAN_B64" in rendered.text
    assert "protected_eval_runner.py" not in rendered.text

    # Legacy custom script override preserved for demo repos
    legacy_spec = JenkinsBlueprintSpec(
        stages=(
            {"key": "checkout", "enabled": True, "parameters": {}},
            {
                "key": "eval",
                "enabled": True,
                "parameters": {
                    "dataset_version_id": dsv_id,
                    "script": "python3 -m eval.run_eval --output eval_report.json",
                },
            },
        ),
        jenkinsfile_mode="GENERATED",
        template_revision=TEMPLATE_VERSION,
        repository_url="file:///mnt/demo-repos/demo",
        stack=stack,
        commit_sha="a" * 40,
        existing_jenkinsfile=None,
    )
    legacy_rendered = gen.render(ctx, legacy_spec)
    assert "python3 -m eval.run_eval --output eval_report.json" in legacy_rendered.text

    # Conflicting metrics across engines rejected at blueprint validation time
    bad_spec = JenkinsBlueprintSpec(
        stages=(
            {"key": "checkout", "enabled": True, "parameters": {}},
            {
                "key": "eval",
                "enabled": True,
                "parameters": {
                    "engines": [
                        {"provider": "deterministic", "enabled": True, "metrics": ["Faithfulness"]},
                    ]
                },
            },
        ),
        jenkinsfile_mode="GENERATED",
        template_revision=TEMPLATE_VERSION,
        repository_url="file:///mnt/demo-repos/demo",
        stack=stack,
        commit_sha="a" * 40,
        existing_jenkinsfile=None,
    )
    with pytest.raises(ServiceError) as exc_info:
        gen.render(ctx, bad_spec)
    assert exc_info.value.status == 422


def test_worker_runner_command_builders_and_sequential_composite_report(tmp_path):
    runner = _load_worker_runner()

    # Track 1 pinned vs Track 2 uv/npx version override (strict list args, shell=False)
    script_p, in_p, out_p = tmp_path / "run.py", tmp_path / "in.json", tmp_path / "out.json"
    pinned_de = runner.build_deepeval_command(script_p, in_p, out_p, version_override=None)
    assert pinned_de[1:] == [str(script_p), "--input", str(in_p), "--output", str(out_p)]

    override_de = runner.build_deepeval_command(script_p, in_p, out_p, version_override="2.8.0")
    assert override_de[:5] == ["uv", "run", "--no-project", "--with", "deepeval==2.8.0"]

    override_pf = runner.build_promptfoo_command(tmp_path / "cfg.json", out_p, version_override="0.111.0")
    assert override_pf[:4] == ["npx", "--yes", "promptfoo@0.111.0", "eval"]

    with pytest.raises(ValueError):
        runner.build_promptfoo_command(tmp_path / "cfg.json", out_p, version_override="0.111.0 && echo hi")

    # End-to-end deterministic execution via worker runner -> ingested cleanly by EvalReportIngestor
    ds_file = tmp_path / "dataset.jsonl"
    case_doc = {
        "case_key": "det-1",
        "input_json": {"q": "hello"},
        "expected_output_json": {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "eq", "path": ["answer"], "value": "world"}],
            }
        },
        "actual_output": {"answer": "world"},
        "external_trace_id": "tr-worker-1",
    }
    ds_file.write_text(json.dumps(case_doc) + "\n", encoding="utf-8")
    report_file = tmp_path / "eval_report.json"
    run_id, dsv_id = str(uuid4()), str(uuid4())

    orig_cwd = Path.cwd()
    try:
        import os
        os.chdir(tmp_path)
        rc = runner.main(
            [
                "--dataset",
                str(ds_file),
                "--output",
                "eval_report.json",
                "--pipeline-run-id",
                run_id,
                "--dataset-version-id",
                dsv_id,
                "--commit-sha",
                "e" * 40,
            ]
        )
    finally:
        os.chdir(orig_cwd)

    assert rc == 0
    raw = report_file.read_bytes()
    expected_hashes = {"det-1": runner.sha256_canonical(case_doc["input_json"])}
    plans = DEFAULT_EVAL_PROVIDER_REGISTRY.plan_stage({}, allow_external_llm=False, has_local_llm=False)
    ingestor = EvalReportIngestor(expected_hashes, allow_external_llm=False)
    parsed = ingestor.import_report(_ctx(), BytesIO(raw), EvalBinding(run_id, dsv_id, 1), expected_plans=plans)
    assert parsed.run.status == "COMPLETED"
    assert parsed.run.engine_versions == {"deterministic": "1.0.0"}
    assert parsed.cases[0].metric_scores_json["StructuredAssertionPass"] == Decimal("1.000000")
    assert parsed.cases[0].external_trace_id == "tr-worker-1"


def test_worker_runner_fail_closed_no_expected_fallback_and_empty_jenkins_env(tmp_path, monkeypatch):
    runner = _load_worker_runner()
    # Empty Jenkins default params must not crash int(...)
    monkeypatch.setenv("AOF_TRIAL_INDEX", "")
    monkeypatch.setenv("AOF_EVAL_TRIALS", "")

    # Case WITHOUT sut_url and WITHOUT actual_output MUST fail closed (never copy expected_output_json!)
    ds_file = tmp_path / "missing_actual.jsonl"
    ds_file.write_text(
        json.dumps(
            {
                "case_key": "no-sut-1",
                "input_json": {"q": "hello"},
                "expected_output_json": {"answer": "secret"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    run_id, dsv_id = str(uuid4()), str(uuid4())
    orig_cwd = Path.cwd()
    try:
        import os
        os.chdir(tmp_path)
        rc = runner.main(
            [
                "--dataset",
                str(ds_file),
                "--output",
                "eval_report.json",
                "--pipeline-run-id",
                run_id,
                "--dataset-version-id",
                dsv_id,
            ]
        )
    finally:
        os.chdir(orig_cwd)

    assert rc == 1
    doc = json.loads((tmp_path / "eval_report.json").read_text(encoding="utf-8"))
    assert doc["run"]["status"] == "ERROR"
    assert doc["cases"][0]["status"] == "ERROR"
    assert doc["cases"][0]["failure_reason"] == "deterministic:MISSING_SUT_OR_ACTUAL_OUTPUT"

    # Promptfoo without target_url or config_path fails closed instead of defaulting to "echo"
    pf_block, pf_cases = runner._run_promptfoo_engine(
        {"provider": "promptfoo", "metrics": ["RedTeamPassRate"], "config": {}},
        [{"case_key": "c1", "input_json": {"q": "hi"}}],
        allow_external_llm=True,
    )
    assert pf_block["status"] == "ERROR"
    assert pf_block["failure_reason"] == "MISSING_PROMPTFOO_TARGET_OR_CONFIG"
    assert pf_cases == {}

    # Promptfoo with plugins enforces EGRESS_DENIED when external=False and local=False
    pf_egress, _ = runner._run_promptfoo_engine(
        {"provider": "promptfoo", "metrics": ["PiiLeakagePassRate"], "config": {"plugins": ["pii"], "target_url": "http://127.0.0.1:8000"}},
        [{"case_key": "c1", "input_json": {"q": "hi"}}],
        allow_external_llm=False,
    )
    assert pf_egress["status"] == "ERROR"
    assert pf_egress["failure_reason"] == "EGRESS_DENIED"


def test_untrusted_agent_dockerfile_pins_oss_engines_and_v2_constraints():
    dockerfile_path = ROOT / "infrastructure" / "jenkins" / "agent-untrusted" / "Dockerfile"
    non_comment_text = "\n".join(
        line
        for line in dockerfile_path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )

    assert f'AOF_PINNED_DEEPEVAL_VERSION="{PINNED_DEEPEVAL_VERSION}"' in non_comment_text
    assert f'AOF_PINNED_PROMPTFOO_VERSION="{PINNED_PROMPTFOO_VERSION}"' in non_comment_text

    pip_segment = non_comment_text.split("/opt/aof-pybase/bin/uv pip install", 1)[1].split("&&", 1)[0]
    assert '"deepeval==${AOF_PINNED_DEEPEVAL_VERSION}"' in pip_segment
    assert '"langchain<1.0"' in pip_segment
    assert '"sentry-sdk<3.0"' in pip_segment

    assert "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1" in non_comment_text
    npm_segment = non_comment_text.split("npm --prefix /opt/aof-nodebase", 1)[1].split("&&", 1)[0]
    assert '"promptfoo@${AOF_PINNED_PROMPTFOO_VERSION}"' in npm_segment


def test_worker_runner_deepeval_v2_track2_constraints_and_v3_omission(tmp_path):
    runner = _load_worker_runner()
    script_p, in_p, out_p = tmp_path / "run.py", tmp_path / "in.json", tmp_path / "out.json"

    v2_cmd = runner.build_deepeval_command(script_p, in_p, out_p, version_override="2.6.5")
    assert v2_cmd == [
        "uv",
        "run",
        "--no-project",
        "--with",
        "deepeval==2.6.5",
        "--with",
        "langchain<1.0",
        "--with",
        "sentry-sdk<3.0",
        "python",
        str(script_p),
        "--input",
        str(in_p),
        "--output",
        str(out_p),
    ]

    v3_cmd = runner.build_deepeval_command(script_p, in_p, out_p, version_override="3.0.0")
    assert v3_cmd == [
        "uv",
        "run",
        "--no-project",
        "--with",
        "deepeval==3.0.0",
        "python",
        str(script_p),
        "--input",
        str(in_p),
        "--output",
        str(out_p),
    ]
    assert "langchain<1.0" not in v3_cmd
    assert "sentry-sdk<3.0" not in v3_cmd

    v20_cmd = runner.build_deepeval_command(script_p, in_p, out_p, version_override="20.0.0")
    assert "langchain<1.0" not in v20_cmd
    assert "sentry-sdk<3.0" not in v20_cmd


def test_worker_runner_promptfoo_no_write_and_isolated_config_dir(tmp_path, monkeypatch):
    runner = _load_worker_runner()
    cfg_p, out_p = tmp_path / "promptfooconfig.json", tmp_path / "out.json"

    pinned_cmd = runner.build_promptfoo_command(cfg_p, out_p, version_override=None)
    override_cmd = runner.build_promptfoo_command(cfg_p, out_p, version_override="0.109.0")
    assert "--no-write" in pinned_cmd
    assert "--no-write" in override_cmd

    inherited_dir = tmp_path / "shared-home-promptfoo"
    monkeypatch.setenv("PROMPTFOO_CONFIG_DIR", str(inherited_dir))

    captured: list[dict[str, object]] = []

    class _FakeCompletedProcess:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_subprocess_run(cmd, *, shell, capture_output, text, check, env, timeout):
        assert shell is False
        assert "--no-write" in cmd
        cfg_file = Path(cmd[cmd.index("--config") + 1])
        out_file = Path(cmd[cmd.index("--output") + 1])
        config_dir = Path(env["PROMPTFOO_CONFIG_DIR"])
        assert config_dir.is_dir()
        assert config_dir != inherited_dir
        assert config_dir.parent == out_file.parent
        captured.append({"cmd": list(cmd), "config_dir": config_dir, "tmp_root": out_file.parent})
        cfg_doc = json.loads(cfg_file.read_text(encoding="utf-8"))
        out_rows = [
            {"metadata": dict(test_row.get("metadata") or {}), "success": True}
            for test_row in cfg_doc.get("tests") or ()
        ]
        out_file.write_text(
            json.dumps(
                {
                    "evalVersion": "0.109.0",
                    "results": {"results": out_rows},
                }
            ),
            encoding="utf-8",
        )
        return _FakeCompletedProcess()

    monkeypatch.setattr(runner.subprocess, "run", _fake_subprocess_run)

    cases = [{"case_key": "c1", "input_json": {"q": "hi"}}]
    eval_block, eval_cases = runner._run_promptfoo_engine(
        {
            "provider": "promptfoo",
            "metrics": ["RedTeamPassRate"],
            "config": {"target_url": "http://127.0.0.1:8000", "suites": ["blackbox_e2e"]},
        },
        cases,
        allow_external_llm=False,
    )
    redteam_block, redteam_cases = runner._run_promptfoo_engine(
        {
            "provider": "promptfoo",
            "version": "0.109.0",
            "metrics": ["PromptInjectionPassRate"],
            "config": {
                "target_url": "http://127.0.0.1:8000",
                "suites": ["redteam_prompt_injection"],
                "plugins": ["prompt-injection"],
            },
        },
        cases,
        allow_external_llm=True,
    )

    assert eval_block["status"] == "COMPLETED"
    assert eval_cases["c1"]["status"] == "PASS"
    assert redteam_block["status"] == "COMPLETED"
    assert redteam_cases["c1"]["status"] == "PASS"
    assert len(captured) == 2
    assert captured[0]["config_dir"] != captured[1]["config_dir"]
    assert not Path(captured[0]["config_dir"]).exists()
    assert not Path(captured[1]["config_dir"]).exists()


def test_eval_config_and_worker_env_propagate_thinking_mode_and_tiered_cny_pricing(monkeypatch):
    import base64

    from app.core.eval_policy import encoded_config
    from app.schemas.governance import ModelProfile

    profile = ModelProfile(
        id="ds-judge",
        name="DeepSeek Flash Judge",
        vendor="deepseek",
        protocol="openai_compatible",
        endpoint="https://api.deepseek.com",
        model="deepseek-flash",
        thinking_mode="disabled",
        billing_currency="CNY",
        input_cost_per_1m="2.00",
        output_cost_per_1m="8.00",
        tiered_pricing_enabled=True,
        off_peak_input_cost_per_1m="1.00",
        off_peak_output_cost_per_1m="4.00",
        peak_hours_window="UTC+8 Mon-Fri 09:00-12:00, 14:00-18:00",
    )
    encoded = encoded_config({"mode": "live", "metrics": ["Faithfulness"]}, {"judge": profile})
    decoded = json.loads(base64.b64decode(encoded).decode("utf-8"))
    judge = decoded["judge"]
    assert judge["thinking_mode"] == "disabled"
    assert judge["billing_currency"] == "CNY"
    assert judge["input_cost_per_1m"] == "2.00"
    assert judge["input_cost_per_1m_usd"] is None
    assert judge["tiered_pricing_enabled"] is True
    assert judge["off_peak_input_cost_per_1m"] == "1.00"
    assert judge["off_peak_output_cost_per_1m"] == "4.00"

    runner = _load_worker_runner()
    for key in ("OPENAI_BASE_URL", "AOF_JUDGE_MODEL", "AOF_JUDGE_VENDOR", "AOF_JUDGE_PROTOCOL", "AOF_JUDGE_THINKING_MODE"):
        monkeypatch.delenv(key, raising=False)
    env = runner._engine_subprocess_env(decoded)
    assert env["OPENAI_BASE_URL"] == "https://api.deepseek.com"
    assert env["AOF_JUDGE_MODEL"] == "deepseek-flash"
    assert env["AOF_JUDGE_VENDOR"] == "deepseek"
    assert env["AOF_JUDGE_PROTOCOL"] == "openai_compatible"
    assert env["AOF_JUDGE_THINKING_MODE"] == "disabled"

    default_profile = ModelProfile(
        id="ds-default",
        name="DeepSeek Default",
        vendor="deepseek",
        endpoint="https://api.deepseek.com",
        model="deepseek-flash",
    )
    decoded_default = json.loads(
        base64.b64decode(
            encoded_config({"mode": "live", "metrics": ["Faithfulness"]}, {"judge": default_profile})
        ).decode("utf-8")
    )
    env_default = runner._engine_subprocess_env(decoded_default)
    assert "AOF_JUDGE_THINKING_MODE" not in env_default
