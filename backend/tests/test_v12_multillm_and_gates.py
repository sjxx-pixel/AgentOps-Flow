import base64
from dataclasses import replace
from decimal import Decimal
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs
from uuid import uuid4
from xml.etree import ElementTree as ET

import httpx
import pytest
from sqlalchemy import select
import test_phase2_eval_and_gates as phase2

from app.adapters.eval import EgressDenied, normalize_deepeval_output
from app.adapters.llm import ModelConfig, ModelProviders
from app.core.redaction import Redactor
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.core.eval_policy import resolve_profiles
from app.domains.evaluations.dispatch import parameters
from app.domains.evaluations.runs import applicable_results
from app.domains.pipelines.journal import redactor_for
from app.reconciliation import reconcile_once
from app.domains.quality_gates.engine import GateEngine
from app.models import PipelineRun, Project, Workspace
from app.schemas.governance import ModelSettings
from app.schemas.quality_gates import Rule
from app.schemas.runs import TriggerRun

pytest_plugins = ["test_pipeline_runs_and_jenkins"]
api = phase2.api
spec = importlib.util.spec_from_file_location(
    "judge",
    Path(__file__).resolve().parents[2]
    / "templates/evaluations/universal_llm_judge.py",
)
assert spec and spec.loader
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
PROFILE = dict(id="one", name="A", model="model-1", endpoint="http://127.0.0.1:11434")
MODELS = "/settings/models"


def credential(request, name, kind, secret):
    return request(
        "POST", "/credentials", 201, json=dict(name=name, kind=kind, secret=secret)
    ).json()["id"]


def context(app):
    wid = app.state.bootstrap_workspace_id
    return AccessContext(Principal(str(uuid4()), wid), wid, "admin", str(uuid4()))


def test_settings_compatibility(api):
    app, request, *_ = api
    cid = credential(request, "legacy", "model", "private-model-token")
    legacy = dict(endpoint=PROFILE["endpoint"], model="legacy", credential_id=cid)
    with app.state.sessions.begin() as db:
        db.get(Workspace, app.state.bootstrap_workspace_id).model_settings_json = legacy
    data = request("GET", MODELS).json()
    assert data["default_profile_id"] == data["profiles"][0]["id"] == "default"
    assert data["profiles"][0]["credential_id"] == cid
    assert request("PUT", MODELS, json=legacy).json() == data
    second = dict(
        PROFILE,
        id="two",
        model="new",
        credential_id=cid,
        input_cost_per_1m_usd="1.234567",
    )
    settings = dict(profiles=[PROFILE, second], default_profile_id="two")
    saved = request("PUT", MODELS, json=settings).json()
    assert saved["model"] == "new" and saved["credential_id"] == cid
    assert saved == request("GET", MODELS).json()
    wrong = credential(request, "wrong", "git", "private-git-token")
    for invalid in [
        PROFILE,
        dict(second, credential_id=wrong),
        dict(second, endpoint="http://169.254.169.254"),
        dict(second, is_local=1),
        dict(second, input_cost_per_1m_usd="-1"),
    ]:
        request("PUT", MODELS, 422, json={"profiles": [PROFILE, invalid]})
    request("PUT", MODELS, 422, json=dict(settings, default_profile_id="unknown"))
    request(
        "PUT",
        MODELS,
        422,
        json={"profiles": [dict(PROFILE, id=str(n)) for n in range(33)]},
    )
    for profiles in (None, []):
        empty = dict(endpoint=None, model=None, credential_id=None, profiles=profiles)
        assert request("PUT", MODELS, json=empty).json() == dict(
            empty, profiles=[], default_profile_id=None
        )


@pytest.mark.parametrize(
    "protocol,path,header",
    [
        ("openai_compatible", "/v1/chat/completions", "Authorization"),
        ("anthropic_messages", "/v1/messages", "x-api-key"),
        (
            "gemini_generate_content",
            "/v1beta/models/model-1:generateContent",
            "x-goog-api-key",
        ),
    ],
)
def test_protocols(api, monkeypatch, protocol, path, header):
    app, request, run, *_ = api
    secret = "vendor-private-token"
    cid = credential(request, "vendor", "llm", secret)
    profile = dict(PROFILE, id="vendor", protocol=protocol, supports_json_mode=False)
    request(
        "PUT",
        MODELS,
        json=dict(
            default_profile_id="vendor",
            profiles=[PROFILE, dict(profile, credential_id=cid)],
        ),
    )
    seen = []

    def handle(req):
        assert req.method == "POST" and req.url.path == path and not req.url.query
        assert secret not in str(req.url) and secret not in req.content.decode()
        assert (
            req.headers[header]
            == ("Bearer " if header == "Authorization" else "") + secret
        )
        body = json.loads(req.content)
        seen.append(body)
        result = (
            dict(
                hypotheses=[secret],
                root_cause_category=None,
                confidence=0.8,
                recommended_fixes=[],
                suggested_cases=[],
            )
            if len(seen) == 1
            else {"score": 0.75}
        )
        text = "```json\n" + json.dumps(result) + "\n```"
        if header == "Authorization":
            assert (
                "response_format" not in body
                and body["messages"][0]["role"] == "system"
            )
            payload = dict(
                choices=[dict(message={"content": text})],
                usage=dict(prompt_tokens=15, completion_tokens=7),
            )
        elif header == "x-api-key":
            expected_tokens = 4096 if len(seen) == 1 else 1024
            assert req.headers["anthropic-version"] == "2023-06-01" and body["system"]
            assert body["max_tokens"] == expected_tokens and len(body["messages"]) == 1
            payload = dict(
                stop_reason="end_turn",
                content=[dict(type="text", text=text)],
                usage=dict(input_tokens=15, output_tokens=7),
            )
        else:
            expected_tokens = 4096 if len(seen) == 1 else 1024
            assert body["systemInstruction"] and body["contents"]
            assert body["generationConfig"] == {"maxOutputTokens": expected_tokens}
            payload = dict(
                candidates=[dict(content={"parts": [{"text": text}]})],
                usageMetadata=dict(promptTokenCount=15, candidatesTokenCount=7),
            )
        return httpx.Response(200, json=payload)

    transport = httpx.MockTransport(handle)
    app.state.llm.transport = transport
    report = request(
        "POST", f"/runs/{run['id']}/diagnostics", 201, json={"use_model": True}
    ).json()
    assert report["hypotheses_json"] == ["********"]
    config = json.dumps({"target": profile, "judge": profile}).encode()
    monkeypatch.setenv("AOF_EVAL_LLM_CONFIG_B64", base64.b64encode(config).decode())
    for role in ("TARGET", "JUDGE"):
        monkeypatch.setenv(f"AOF_{role}_LLM_API_KEY", secret)
    records = []
    target, judge = [
        worker.UniversalLLMClient.from_env(
            role, transport=transport, usage_records=records
        )
        for role in ("target", "judge")
    ]
    monkeypatch.setenv("AOF_ALLOW_EXTERNAL_LLM", "false")
    with pytest.raises(PermissionError, match="EGRESS_DENIED"):
        target.complete("system", "user")
    assert len(seen) == 1 and not records
    monkeypatch.setenv("AOF_ALLOW_EXTERNAL_LLM", "true")
    _, prompt, completion, latency = target.complete("test", "hello")
    assert (prompt, completion) == (15, 7) and latency >= 0
    assert worker.score_faithfulness(judge, "answer", ["context"]) == Decimal(".75")
    assert worker.score_multiturn_consistency(judge, ["user"], "answer") == Decimal(
        ".75"
    )
    assert worker.score_answer_relevancy(judge, "q", "a") == Decimal(".75")
    assert worker.p50_latency_ms(records) == worker.p95_latency_ms(records) == latency
    assert worker.compute_estimated_cost_usd(records) is None


@pytest.mark.parametrize(
    "reason,block",
    [
        ("end_turn", {"type": "tool_use"}),
        ("max_tokens", {"type": "text", "text": "partial"}),
    ],
)
def test_unexpected_anthropic_action(reason, block):
    def handle(req):
        assert req.url.path == "/v1/messages"
        return httpx.Response(200, json={"stop_reason": reason, "content": [block]})

    transport = httpx.MockTransport(handle)
    endpoint = PROFILE["endpoint"] + "/v1"
    config = ModelConfig(endpoint, "m", None, None, "anthropic_messages")
    adapter = ModelProviders(transport).configured(config, Redactor())
    ctx = AccessContext(Principal("p", "w"), "w", "admin", "test")
    with pytest.raises(ServiceError):
        adapter._request(ctx, [{"content": "system"}, {"content": "user"}])
    client = worker.UniversalLLMClient(
        dict(
            PROFILE,
            protocol=config.protocol,
            endpoint=endpoint + "/messages",
            is_local=True,
        ),
        transport=transport,
    )
    with pytest.raises(ValueError, match="Unexpected model action"):
        client.complete("system", "user")


def test_worker_accounting_and_sources(monkeypatch):
    records = [
        dict(
            role="target",
            prompt_tokens=100,
            completion_tokens=200,
            latency_ms=n,
            input_cost_per_1m_usd="2",
            output_cost_per_1m_usd="3",
        )
        for n in range(1, 21)
    ]
    records.append(dict(records[0], role="judge", latency_ms=90000))
    assert worker.p50_latency_ms(records) == 10 and worker.p95_latency_ms(records) == 19
    assert worker.compute_estimated_cost_usd(records) == "0.016800"
    records[-1]["completion_tokens"] = None
    assert worker.compute_estimated_cost_usd(records) is None
    score = worker.score_source_attribution
    assert score([], [], True, True) == 1 and score(["x"], [], True, True) == 0
    assert (
        score(["a"], ["a", "b"], False, False) == 0
        and score(["a"], ["a"], False, False) == 1
    )
    assert score([], None, False, False) is None
    monkeypatch.delenv("AOF_ALLOW_EXTERNAL_LLM", raising=False)

    def respond(req):
        assert "response_format" in json.loads(req.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    local = worker.UniversalLLMClient(
        dict(PROFILE, is_local=True), transport=httpx.MockTransport(respond)
    )
    assert local.complete("test", "test", json_mode=True)[:3] == ("ok", None, None)


def test_relative():
    rule = Rule(
        **dict(phase2.RULE, source="BASELINE_DELTA", threshold="-0.05")
    ).model_dump(mode="json")
    assert rule["delta_mode"] == "ABSOLUTE"
    policy = SimpleNamespace(enabled=True, block_warning=False, rules_json=[rule])
    target = replace(phase2.EVIDENCE, metrics={rule["metric"]: "0.755"})

    def evaluate(base):
        return GateEngine.evaluate(
            policy, target=target, base=replace(target, metrics={rule["metric"]: base})
        )

    assert evaluate("0.800").verdict == "PASS"
    rule["delta_mode"] = "RELATIVE"
    outcome = evaluate("0.800")
    assert outcome.verdict == "FAIL" and outcome.results[0]["observed"] == "-0.056250"
    assert (
        evaluate("0").verdict == "ERROR"
        and evaluate("0").classification == "UNCOMPUTABLE_METRIC"
    )


def test_deepeval():
    for allowed, reason in [(False, "EGRESS_DENIED"), (True, "MODEL_UNAVAILABLE")]:
        doc = json.loads(
            normalize_deepeval_output(
                {}, [], judge_configured=False, allow_external_llm=allowed
            )
        )
        assert doc["run"]["failure_reason"] == reason
    metrics = [
        dict(name=name, score=1)
        for name in ["Multi Turn Consistency", "Source Attribution Accuracy", "Other"]
    ]
    case = dict(case_key="a", input_hash="a", metrics_data=metrics)
    assert set(
        json.loads(normalize_deepeval_output({}, [case]))["run"]["metrics_json"]
    ) == {"MultiTurnConsistency", "SourceAttributionAccuracy", "custom.Other"}


def blueprint(request, run, version, config):
    stages = [
        dict(key=k, enabled=True, parameters={})
        for k in ("checkout", "unit_tests", "eval", "build_image")
    ]
    stages[2]["parameters"] = dict(
        dataset_version_id=version["id"], model_config_json=config
    )
    return request(
        "POST",
        f"/projects/{run['project_id']}/pipeline-blueprints",
        201,
        json=dict(
            existing_jenkinsfile_mode="GENERATED", expected_revision=1, stages=stages
        ),
    ).json()


@pytest.mark.parametrize(
    "bad",
    [
        {"mode": "live"},
        {"target": {"provider": "remote"}},
        {"judge": {"endpoint": "https://outside.example"}},
        {"items": [{"external_llm": True}]},
        {"nested": {"judge_profile_id": "one"}},
        {"judge": {"profile_id": "one", "is_local": True}},
    ],
)
def test_nested_policy(bad):
    with pytest.raises(EgressDenied):
        resolve_profiles(bad, ModelSettings(profiles=[PROFILE]).by_id, False)
    for key in ("Aof_future", "AOF_JUDGE_LLM_API_KEY", "aof_eval_llm_config_b64"):
        with pytest.raises(ValueError):
            TriggerRun(blueprint_id=uuid4(), parameters={key: "1"})


def test_preflight_and_report_egress(api, tmp_path):
    app, request, run, version, _, jenkins = api
    ctx = context(app)
    request("PUT", MODELS, json={"profiles": [PROFILE]})
    bad = {"judge": {"nested": [{"target_profile_id": "one"}]}}
    bp = blueprint(request, run, version, bad)
    pid = run["project_id"]
    hook = credential(request, "hook", "webhook", "hook-secret")
    with app.state.sessions.begin() as db:
        project = db.get(Project, pid)
        project.webhook_credential_id = hook
        project.webhook_branch_filter = "main"
        for model, message in [
            (bad, "EGRESS_DENIED"),
            ({"judge_profile_id": "absent"}, "Unknown model profile"),
        ]:
            config = {
                "stages": [
                    dict(
                        key="eval",
                        enabled=True,
                        parameters=dict(
                            dataset_version_id=version["id"], model_config_json=model
                        ),
                    )
                ]
            }
            with pytest.raises(ServiceError, match=message):
                parameters(db, ctx, pid, config)
    rejected = request(
        "POST",
        f"/projects/{pid}/runs",
        422,
        headers={"Idempotency-Key": "blocked"},
        json={"blueprint_id": bp["id"]},
    )
    assert "EGRESS_DENIED" in rejected.text
    hook_req = request(
        "POST",
        f"/webhooks/gitee/{pid}",
        422,
        headers={"X-Gitee-Token": "hook-secret"},
        json={"ref": "refs/heads/main", "after": run["commit_sha"]},
    )
    assert "EGRESS_DENIED" in hook_req.text
    with app.state.sessions() as db:
        assert (
            db.scalar(select(PipelineRun).where(PipelineRun.blueprint_id == bp["id"]))
            is None
        )
    assert not jenkins.dispatch_calls
    report = phase2.demo_report(tmp_path, "healthy", run["id"], version["id"])
    report["run"]["model_config_json"] = {"judge_profile_id": "missing"}
    assert (
        "Unknown model profile"
        in request("POST", "/eval-runs/import", 422, json=report).text
    )
    report["run"]["model_config_json"] = bad
    assert (
        "EGRESS_DENIED" in request("POST", "/eval-runs/import", 422, json=report).text
    )


def test_profile_changed_before_dispatch_and_retry(api):
    app, request, original, version, _, jenkins = api
    request(
        "POST",
        f"/runs/{original['id']}/cancel",
        202,
        headers={"Idempotency-Key": "abandon"},
        json={"version_no": original["version_no"]},
    )
    request("PUT", MODELS, json={"profiles": [dict(PROFILE, is_local=True)]})
    bp = blueprint(request, original, version, {"judge_profile_id": "one"})
    accepted = request(
        "POST",
        f"/projects/{original['project_id']}/runs",
        202,
        headers={"Idempotency-Key": "allowed"},
        json={"blueprint_id": bp["id"]},
    ).json()
    request("PUT", MODELS, json={"profiles": [PROFILE]})
    reconcile_once(app)
    assert jenkins.dispatch_calls == 0
    assert (
        request("GET", f"/runs/{accepted['id']}").json()["run"]["status"] == "ABORTED"
    )
    retry = request(
        "POST",
        f"/runs/{accepted['id']}/retry",
        422,
        headers={"Idempotency-Key": "retry-denied"},
        json={},
    )
    assert "EGRESS_DENIED" in retry.text


def test_jenkins_scope_and_rotation(api, tmp_path):
    app, request, run, version, _, jenkins = api
    ctx = context(app)
    secrets = ["target-private-canary", "judge-private-canary"]
    ids = [
        credential(request, kind, kind, value)
        for kind, value in zip(("llm", "model"), secrets, strict=True)
    ]
    profiles = [
        dict(PROFILE, id=role, is_local=True, credential_id=cid)
        for role, cid in zip(("t", "j"), ids, strict=True)
    ]
    request("PUT", MODELS, json=dict(profiles=profiles))
    config = dict(
        mode="local_rule",
        metrics=["Faithfulness"],
        target_profile_id="t",
        judge_profile_id="j",
    )
    bp = blueprint(request, run, version, config)
    request(
        "POST",
        f"/runs/{run['id']}/cancel",
        202,
        headers={"Idempotency-Key": "cancel"},
        json={"version_no": run["version_no"]},
    )
    new = request(
        "POST",
        f"/projects/{run['project_id']}/runs",
        202,
        headers={"Idempotency-Key": "bound"},
        json={"blueprint_id": bp["id"]},
    ).json()
    docs = []
    params = {}

    def capture(req):
        if req.url.path.endswith(("createCredentials", "createItem")):
            docs.append(ET.fromstring(req.content))
        if req.url.path.endswith("/buildWithParameters"):
            params.update(parse_qs(req.content.decode()))
        return jenkins.handle(req)

    app.state.ci.transport = httpx.MockTransport(capture)
    reconcile_once(app)
    assert jenkins.dispatch_calls == 1
    first, second, job = docs
    assert {d.findtext("secret") for d in (first, second)} == set(secrets)
    for doc in (first, second):
        assert (
            doc.tag
            == "org.jenkinsci.plugins.plaincredentials.impl.StringCredentialsImpl"
        )
        assert doc.findtext("id").startswith("aof-llm-")
    script = job.findtext("definition/script")
    before, rest = script.split("stage('eval')")
    steps, after = rest.split("post {", 1)
    assert (
        "stage('checkout')" in before
        and "stage('unit_tests')" in before
        and "stage('build_image')" in after
    )
    assert "withCredentials([string(" in steps and "AOF_EVAL_LLM_CONFIG_B64" in before
    for role in ("TARGET", "JUDGE"):
        variable = f"AOF_{role}_LLM_API_KEY"
        assert (
            variable in steps
            and variable not in before + after
            and variable not in params
        )
    public = json.loads(base64.b64decode(params["AOF_EVAL_LLM_CONFIG_B64"][0]))
    assert (
        public["target"]["profile_id"] == "t" and public["judge"]["profile_id"] == "j"
    )
    assert public["metrics"] == ["Faithfulness"] and "credential_id" not in str(public)
    assert not any(
        value in script + str(public) + str(params) for value in secrets + ids
    )
    request("PUT", "/credentials/" + ids[0], json={"secret": "replacement-key"})
    redactor = redactor_for(app.state, ctx)
    assert redactor.feed(secrets[0][:6]) == ""
    assert (
        redactor.feed(secrets[0][6:] + " " + secrets[1] + " replacement-key\n")
        == "******** ******** ********\n"
    )
    report = phase2.demo_report(tmp_path, "healthy", new["id"], version["id"])
    report["run"]["model_config_json"] = public
    report["cases"][0]["evidence_json"] = {"private": " ".join(secrets)}
    saved = request("POST", "/eval-runs/import", 201, json=report).json()
    assert saved["metrics_json"]["Faithfulness"] == "1.000000"
    text = request("GET", f"/eval-runs/{saved['id']}/cases?page_size=100").text
    assert "******** ********" in text and not any(s in text for s in secrets)


def test_applicability():
    def case(contexts=None, expected=None, category="normal", **inputs):
        return SimpleNamespace(
            expected_contexts_json=contexts,
            expected_output_json=expected,
            category=category,
            input_json=inputs,
            expected_tools_json=None,
        )

    members = dict(
        routing=case(
            expected={"intent": "sales"},
            messages=[{"role": "system"}, {"role": "user"}],
        ),
        rag=case(["a"]),
        zero=case([]),
        refusal=case(expected={"refused": True}),
        labeled=case(category="multi-turn"),
        conversation=case(turns=["a", "b"]),
        prior=case(history=["a"]),
    )
    results = [{"case_key": k, "metric_scores_json": {}} for k in members]

    def keys(metric):
        return {r["case_key"] for r in applicable_results(metric, results, members)}

    assert keys("MultiTurnConsistency") == {"labeled", "conversation", "prior"}
    assert keys("SourceAttributionAccuracy") == {"rag", "zero", "refusal"}
    assert keys("Faithfulness") == {"rag", "refusal"}
    for metric in ("MRR", "Recall@5", "ContextPrecision", "ContextRecall"):
        assert keys(metric) == {"rag"}


def test_missing_applicable_scores(api, tmp_path):
    _, request, run, version, *_ = api
    report = phase2.demo_report(tmp_path, "healthy", run["id"], version["id"])
    metrics = ("MultiTurnConsistency", "SourceAttributionAccuracy", "Faithfulness")
    for result in report["cases"]:
        result["metric_scores_json"]["SourceAttributionAccuracy"] = "1"
    for metric in metrics:
        report["run"]["metrics_json"][metric] = "1"
        next(c for c in report["cases"] if c["case_key"] == "refund-wrong-followup")[
            "metric_scores_json"
        ].pop(metric)
    saved = request("POST", "/eval-runs/import", 201, json=report).json()
    assert all(saved["metrics_json"][key] is None for key in metrics)


def test_audit_hardening_local_endpoint_and_scheduled_live_mode(api, tmp_path):
    app, request, run, version, *_ = api
    ctx = context(app)
    # 1. Public cloud endpoint cannot claim is_local=True to bypass egress guard
    rejected = request(
        "PUT",
        "/settings/models",
        422,
        json={
            "profiles": [
                {
                    "id": "fake-local-cloud",
                    "name": "Fake Local Cloud",
                    "vendor": "deepseek",
                    "protocol": "openai_compatible",
                    "endpoint": "https://api.deepseek.com",
                    "model": "deepseek-v4-pro",
                    "is_local": True,
                }
            ]
        },
    )
    assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"

    # 2. Scheduled live mode rejects silent offline/deterministic report masquerade
    from app.adapters.protocols import EvalBinding
    from app.domains.evaluations.runs import import_report

    spoofed = phase2.demo_report(tmp_path, "healthy", run["id"], version["id"])
    spoofed["run"]["model_config_json"] = {"mode": "deterministic"}
    raw = json.dumps(spoofed).encode("utf-8")
    with app.state.sessions.begin() as db:
        row = import_report(
            db,
            ctx,
            raw,
            EvalBinding(run["id"], version["id"], 1),
            redactor_for(app.state, ctx),
            scheduled=True,
            stage={"dataset_version_id": version["id"], "model_config_json": {"mode": "live"}},
        )
        assert row.status == "ERROR"
        assert row.failure_reason == "EVALUATOR_FAILURE"


def test_grounded_qa_4probe_overfitting_and_missing_report_gate(api, tmp_path):
    import os
    import subprocess
    import sys
    from app.adapters.protocols import DeploymentSnapshot, ExecutionRef, LookupResult
    from app.models import Artifact

    class SimulatedTarget:
        def __init__(self):
            self.executions = {}

        def start(self, ctx, spec, token):
            self.executions[token] = spec
            return ExecutionRef("sim-target", token, None, 1)

        def find(self, ctx, token):
            return LookupResult("FOUND", ExecutionRef("sim-target", token, None, 1))

        def observe(self, ctx, ref):
            return DeploymentSnapshot("HEALTHY", {"passed": True}, {"passed": True})

    app, request, original, *_ = api
    jenkins = api[5]
    request(
        "POST",
        f"/runs/{original['id']}/cancel",
        202,
        headers={"Idempotency-Key": "cancel-seed"},
        json={"version_no": original["version_no"]},
    )
    pid = original["project_id"]
    root = f"/projects/{pid}"
    demo_dir = Path(__file__).resolve().parents[2] / "examples/grounded-qa-agent"

    # Import 4-probe anti-overfitting dataset (S1=A blue, S2=B green, C=undocumented)
    ds = request(
        "POST",
        "/datasets",
        201,
        json={"project_id": pid, "name": "grounded-qa-4probes", "sensitivity_level": "INTERNAL"},
    ).json()
    raw_jsonl = (demo_dir / "eval/dataset_v1.jsonl").read_text(encoding="utf-8")
    dsv = request(
        "POST",
        f"/datasets/{ds['id']}/versions/import",
        201,
        json={"version_tag": "v1", "jsonl": raw_jsonl},
    ).json()
    assert dsv["case_count"] == 4 and dsv["critical_case_count"] == 4

    # Configure deterministic release quality gate requiring 100% critical & source attribution
    request(
        "PUT",
        root + "/quality-gate-policy",
        json={
            "expected_revision": 1,
            "enabled": True,
            "block_warning": False,
            "rules": [
                {
                    "id": "critical-probes",
                    "source": "EVAL",
                    "metric": "CriticalCasePassRate",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                },
                {
                    "id": "source-attribution",
                    "source": "EVAL",
                    "metric": "SourceAttributionAccuracy",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                },
            ],
        },
    )

    # Simulated Staging environment for verifying release allowance vs retention of previous release
    env_row = request(
        "POST",
        root + "/environments",
        201,
        json={"name": "Staging", "require_manual_approval": False},
    ).json()
    target = SimulatedTarget()
    app.state.deployment_provider = target

    stages_with_eval = [
        {"key": "checkout", "enabled": True, "parameters": {}},
        {"key": "unit_tests", "enabled": True, "parameters": {}},
        {"key": "eval", "enabled": True, "parameters": {"dataset_version_id": dsv["id"]}},
    ]
    bp_eval = request(
        "POST",
        root + "/pipeline-blueprints",
        201,
        json={
            "existing_jenkinsfile_mode": "GENERATED",
            "expected_revision": 1,
            "stages": stages_with_eval,
        },
    ).json()

    def run_demo_suite(profile_name: str, run_id: str) -> dict:
        sub_env = {
            **os.environ,
            "PYTHONPATH": str(demo_dir),
            "AGENT_PROFILE": profile_name,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        # Unit tests stay 10/10 green on BOTH healthy and overfitted candidates!
        unit = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"],
            cwd=demo_dir,
            env=sub_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "10 passed" in unit.stdout
        out_path = tmp_path / f"grounded_{profile_name}_{run_id}.json"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "eval.run_eval",
                "--dataset",
                "eval/dataset_v1.jsonl",
                "--output",
                str(out_path),
                "--pipeline-run-id",
                run_id,
                "--dataset-version-id",
                dsv["id"],
            ],
            cwd=demo_dir,
            env=sub_env,
            check=True,
        )
        return json.loads(out_path.read_text(encoding="utf-8"))

    active_report: dict | None = None

    def handle_ci(req):
        path = req.url.path
        if path.endswith("/artifact/eval_report.json"):
            if active_report is None:
                return httpx.Response(404)
            return httpx.Response(200, json=active_report)
        if path.endswith("/7/api/json"):
            return httpx.Response(
                200, json={"building": False, "result": "SUCCESS", "actions": jenkins.actions}
            )
        if path.endswith("wfapi/describe"):
            return httpx.Response(200, json={"stages": [{"name": "eval", "status": "SUCCESS"}]})
        return jenkins.handle(req)

    app.state.ci.transport = httpx.MockTransport(handle_ci)

    def register_oci_artifact(run_obj: dict, digest_char: str) -> dict:
        import hashlib
        from io import BytesIO
        from app.core.context import AccessContext, Principal

        tag = "grounded-qa:" + run_obj["commit_sha"]
        raw = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "config": {
                    "mediaType": "application/vnd.oci.image.config.v1+json",
                    "digest": "sha256:" + digest_char * 64,
                    "size": 128,
                },
                "layers": [
                    {
                        "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                        "digest": "sha256:" + (digest_char * 63 + "f"),
                        "size": 1024,
                    }
                ],
                "annotations": {
                    "org.opencontainers.image.ref.name": tag,
                    "org.opencontainers.image.revision": run_obj["commit_sha"],
                },
            }
        ).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        ctx = AccessContext(
            Principal("fixture", app.state.bootstrap_workspace_id),
            app.state.bootstrap_workspace_id,
            "admin",
            "fixture",
        )
        stored = app.state.artifacts.put(ctx, BytesIO(raw), digest)
        with app.state.sessions.begin() as db:
            db.add(
                Artifact(
                    workspace_id=app.state.bootstrap_workspace_id,
                    project_id=pid,
                    pipeline_run_id=run_obj["id"],
                    name=tag,
                    content_sha256=stored.sha256,
                    size_bytes=stored.size_bytes,
                    media_type="application/vnd.oci.image.manifest.v1+json",
                    storage_key=stored.storage_key,
                )
            )
        return {
            "environment_id": env_row["id"],
            "pipeline_run_id": run_obj["id"],
            "image_tag": tag,
            "image_digest": stored.sha256,
        }

    # 1. Baseline healthy version: 4/4 probes pass -> Gate PASS -> simulated release allowed
    run_healthy = request(
        "POST",
        root + "/runs",
        202,
        headers={"Idempotency-Key": "grounded-healthy"},
        json={"blueprint_id": bp_eval["id"]},
    ).json()
    active_report = run_demo_suite("healthy", run_healthy["id"])
    for _ in range(5):
        reconcile_once(app)
    assert request("GET", f"/runs/{run_healthy['id']}").json()["run"]["status"] == "SUCCEEDED"
    dec_healthy = request("GET", f"/runs/{run_healthy['id']}/gate-decision").json()["decision"]
    assert dec_healthy["verdict"] == "PASS"
    eval_healthy_id = dec_healthy["eval_run_id"]

    rel_1 = request(
        "POST",
        root + "/releases",
        202,
        headers={"Idempotency-Key": "rel-healthy"},
        json=register_oci_artifact(run_healthy, "1"),
    ).json()
    for _ in range(3):
        reconcile_once(app)
    assert (
        request("GET", f"/releases/{rel_1['id']}/lineage").json()["environment"][
            "current_healthy_release_id"
        ]
        == rel_1["id"]
    )

    # 2. Overfitted candidate: 10/10 unit tests pass, only A-original & C pass (2/4) -> GATE_BLOCKED
    run_overfit = request(
        "POST",
        root + "/runs",
        202,
        headers={"Idempotency-Key": "grounded-overfit"},
        json={"blueprint_id": bp_eval["id"]},
    ).json()
    active_report = run_demo_suite("overfitted", run_overfit["id"])
    for _ in range(5):
        reconcile_once(app)
    assert request("GET", f"/runs/{run_overfit['id']}").json()["run"]["status"] == "GATE_BLOCKED"
    dec_overfit = request("GET", f"/runs/{run_overfit['id']}/gate-decision").json()["decision"]
    assert dec_overfit["verdict"] == "FAIL"
    eval_overfit_id = dec_overfit["eval_run_id"]

    # Compare lists exact paraphrase & entity-switch failures
    cmp_doc = request(
        "GET",
        root + "/compare",
        params={"base_run_id": eval_healthy_id, "target_run_id": eval_overfit_id},
    ).json()
    assert cmp_doc["comparability"] == "DIRECT"
    assert cmp_doc["newly_failed_cases"] == ["light-a-paraphrase", "light-b-switch"]

    # Release blocked (409 GATE_BLOCKED) and previous healthy release preserved
    blocked_overfit = request(
        "POST",
        root + "/releases",
        409,
        headers={"Idempotency-Key": "rel-overfit"},
        json=register_oci_artifact(run_overfit, "2"),
    ).json()
    assert blocked_overfit["error"]["code"] == "GATE_BLOCKED"
    assert (
        request("GET", root + "/environments").json()["items"][0]["current_healthy_release_id"]
        == rel_1["id"]
    )

    # 3. Evaluator skipped / did not run -> Not Evaluated (ERROR + MISSING_REPORT, eval_run_id=None) -> non-waivable & blocked
    bp_no_eval = request(
        "POST",
        root + "/pipeline-blueprints",
        201,
        json={
            "existing_jenkinsfile_mode": "GENERATED",
            "expected_revision": 2,
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {"key": "unit_tests", "enabled": True, "parameters": {}},
            ],
        },
    ).json()
    run_unscored = request(
        "POST",
        root + "/runs",
        202,
        headers={"Idempotency-Key": "grounded-unscored"},
        json={"blueprint_id": bp_no_eval["id"]},
    ).json()
    active_report = None
    for _ in range(5):
        reconcile_once(app)
    assert request("GET", f"/runs/{run_unscored['id']}").json()["run"]["status"] == "GATE_BLOCKED"
    dec_unscored = request("GET", f"/runs/{run_unscored['id']}/gate-decision").json()["decision"]
    assert dec_unscored["verdict"] == "ERROR"
    assert dec_unscored["error_classification"] == "MISSING_REPORT"
    assert dec_unscored["eval_run_id"] is None
    request(
        "POST",
        f"/runs/{run_unscored['id']}/gate-waiver",
        409,
        headers={"Idempotency-Key": "waive-unscored"},
        json={"reason": "Attempt override without evaluation"},
    )
    blocked_unscored = request(
        "POST",
        root + "/releases",
        409,
        headers={"Idempotency-Key": "rel-unscored"},
        json=register_oci_artifact(run_unscored, "3"),
    ).json()
    assert blocked_unscored["error"]["code"] == "GATE_BLOCKED"
    assert (
        request("GET", root + "/environments").json()["items"][0]["current_healthy_release_id"]
        == rel_1["id"]
    )

