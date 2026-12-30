import json
import os
import subprocess
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace


import httpx
import pytest

from app.domains.quality_gates.engine import Evidence, GateEngine, comparability
from app.reconciliation import reconcile_once
from app.models import AuditEntry, WorkspaceMembership
from sqlalchemy import select
pytest_plugins = ["test_pipeline_runs_and_jenkins"]

DEMO = Path(__file__).resolve().parents[2] / "examples/order-support-agent"
RULE = dict(id="critical",source="EVAL",metric="CriticalCasePassRate",comparison="GE",threshold="1",severity="BLOCK")
EVIDENCE = Evidence("project","content","config",1,{"CriticalCasePassRate":"1"},"COMPLETED",None)


@pytest.mark.parametrize("enabled,severity,observed,block_warning,verdict,delivery", [
    (True,"BLOCK","1",False,"PASS","SUCCEEDED"),
    (True,"BLOCK","0.999999",False,"FAIL","GATE_BLOCKED"),
    (True,"WARN","0.9",False,"WARNING","SUCCEEDED"),
    (True,"WARN","0.9",True,"WARNING","GATE_BLOCKED"),
    (False,"BLOCK",None,True,"SKIPPED","SUCCEEDED"),
])
def test_verdict(enabled,severity,observed,block_warning,verdict,delivery):
    policy = SimpleNamespace(enabled=enabled,block_warning=block_warning,rules_json=[RULE | {"severity":severity}])
    result = GateEngine.evaluate(policy,target=replace(EVIDENCE,metrics={RULE["metric"]:observed}))
    assert (result.verdict,result.delivery) == (verdict,delivery)


@pytest.mark.parametrize("target,source,crash,reason", [
    (None,"EVAL",False,"MISSING_REPORT"), (EVIDENCE,"TEST",False,"MISSING_REPORT"),
    (EVIDENCE,"EVAL",True,"EVALUATOR_FAILURE"),
    (replace(EVIDENCE,case_count=0),"EVAL",False,"EMPTY_DATASET"),
    (replace(EVIDENCE,status="ERROR",failure_reason="MODEL_UNAVAILABLE"),"EVAL",False,"MODEL_UNAVAILABLE"),
    (replace(EVIDENCE,status="ERROR",failure_reason="MISSING_ENGINE_REPORT"),"EVAL",False,"MISSING_ENGINE_REPORT"),
    (replace(EVIDENCE,status="ERROR",failure_reason="ENGINE_SCHEMA_MISMATCH"),"EVAL",False,"ENGINE_SCHEMA_MISMATCH"),
    (replace(EVIDENCE,status="ERROR",failure_reason="ENGINE_VERSION_MISMATCH"),"EVAL",False,"ENGINE_VERSION_MISMATCH"),
    (replace(EVIDENCE,status="ERROR",failure_reason="METRIC_OWNERSHIP_CONFLICT"),"EVAL",False,"METRIC_OWNERSHIP_CONFLICT"),
    (replace(EVIDENCE,metrics={}),"EVAL",False,"UNCOMPUTABLE_METRIC"),
    (EVIDENCE,"BASELINE_DELTA",False,"INCOMPATIBLE_BASELINE"),
])
def test_gate_errors(target,source,crash,reason):
    policy = SimpleNamespace(enabled=True,block_warning=False,rules_json=[RULE | {"source":source}])
    result = GateEngine.evaluate(policy,target=target,evaluator_failed=crash)
    assert (result.verdict,result.classification,result.delivery) == ("ERROR",reason,"GATE_BLOCKED")
    if crash:
        policy.enabled = False
        assert GateEngine.evaluate(policy,evaluator_failed=True).delivery == "GATE_BLOCKED"


def test_comparability_and_delta():
    assert comparability(EVIDENCE,None) == "NO_BASELINE"
    assert comparability(EVIDENCE,EVIDENCE) == "DIRECT"
    assert comparability(EVIDENCE,replace(EVIDENCE,config_hash="other")) == "LIMITED"
    assert comparability(EVIDENCE,replace(EVIDENCE,content_hash="other")) == "INCOMPATIBLE"
    v1 = replace(EVIDENCE, engine_versions={"deterministic": "1.0.0", "deepeval": "2.6.5"})
    v2 = replace(EVIDENCE, engine_versions={"deterministic": "1.0.0", "deepeval": "2.7.0"})
    assert comparability(v1, v1) == "DIRECT"
    assert comparability(v2, v1) == "LIMITED"
    base = replace(EVIDENCE,metrics={RULE["metric"]:"0.999999"})
    policy = SimpleNamespace(enabled=True,block_warning=False,rules_json=[RULE | {"source":"BASELINE_DELTA","threshold":"0.000001"}])
    outcome = GateEngine.evaluate(policy,target=EVIDENCE,base=base)
    assert outcome.verdict == "PASS" and outcome.results[0]["observed"] == "0.000001"
    drift_out = GateEngine.evaluate(policy, target=v2, base=replace(v1, metrics={RULE["metric"]: "0.999999"}))
    assert (drift_out.verdict, drift_out.comparability, drift_out.classification, drift_out.delivery) == (
        "ERROR", "LIMITED", "INCOMPATIBLE_BASELINE", "GATE_BLOCKED"
    )


def demo_report(tmp_path,profile,run_id,version_id):
    path = tmp_path / (profile + ".json")
    subprocess.run([sys.executable,"-m","eval.run_eval","--dataset","eval/dataset_v1.jsonl","--output",str(path),
                    "--pipeline-run-id",run_id,"--dataset-version-id",version_id],
                   cwd=DEMO,check=True,env={**os.environ,"PYTHONPATH":str(DEMO),"AGENT_PROFILE":profile,
                                             "LLM_MODE":"mock","PYTHONDONTWRITEBYTECODE":"1"})
    return json.loads(path.read_bytes())


@pytest.fixture
def api(pipeline):
    app,client,headers,jenkins,trigger,_,_ = pipeline
    run = trigger()
    def request(method,path,status=200,**args):
        response = client.request(method,"/api/v1"+path,headers=headers | args.pop("headers",{}),**args)
        assert response.status_code == status,response.text
        return response
    inputs = dict(project_id=run["project_id"],name="order-support",sensitivity_level="RESTRICTED")
    request("POST","/datasets",422,json=inputs | {"allow_external_llm":True})
    dataset = request("POST","/datasets",201,json=inputs).json()
    raw = (DEMO / "eval/dataset_v1.jsonl").read_text(encoding="utf8")
    path = f"/datasets/{dataset['id']}/versions"
    version = request("POST",path+"/import",201,json=dict(version_tag="v1",jsonl=raw)).json()
    return app,request,run,version,path,jenkins


def test_immutable_dataset_and_demo_import(api,tmp_path):
    app,request,run,version,path,_ = api
    exported = request("GET",path+"/v1/export")
    assert exported.headers["ETag"] == f'"{version["content_sha256"]}"'
    cases = exported.json()["cases"]
    assert [c["case_key"] for c in cases] == sorted(c["case_key"] for c in cases)
    assert request("POST",path+"/import",json=dict(version_tag="v1",cases=cases[::-1])).json()["id"] == version["id"]
    request("POST",path+"/import",409,json=dict(version_tag="v1",cases=[]))
    empty = request("POST",path+"/import",201,json=dict(version_tag="empty",cases=[])).json()
    assert empty["case_count"] == empty["critical_case_count"] == 0
    assert request("GET",path).json()["items"][0]["id"] == empty["id"]
    old = demo_report(tmp_path,"healthy",run["id"],version["id"])
    imported = request("POST","/eval-runs/import",201,json=old).json()
    assert Decimal(imported["metrics_json"]["CriticalCasePassRate"]) == 1
    assert imported["estimated_cost_usd"] is imported["prompt_version"] is imported["commit_sha"] is None
    next_run = request("POST",f"/projects/{run['project_id']}/runs",202,headers={"Idempotency-Key":"next"},
                       json={"blueprint_id":run["blueprint_id"]}).json()
    new = demo_report(tmp_path,"regressed",next_run["id"],version["id"])
    new["cases"][0]["evidence_json"] = {"note":"Bearer secret-canary"}
    raw = "\n".join(map(json.dumps,[dict(type="run",schema_version=1,run=new["run"])] +
                       [dict(type="case",case=c) for c in new["cases"]]))+"\n"
    item = request("POST","/eval-runs/import",201,content=raw).json()
    assert request("POST","/eval-runs/import",201,json=new).json()["id"] == item["id"]
    case_path = f"/eval-runs/{item['id']}/cases"
    response = request("GET",case_path)
    assert response.json()["total"] == version["case_count"] and "secret-canary" not in response.text
    failed = request("GET",case_path+"?status=FAIL").json()["items"][0]["result"]
    review = request("PATCH",case_path+"/"+failed["case_id"],json={"review_status":"ACCEPTED"}).json()
    assert review["review_status"] == "ACCEPTED"
    # Duplicate promote-failures route is retired; failures flow through candidate staging.
    request(
        "POST",
        f"/eval-runs/{item['id']}/promote-failures",
        404,
        headers={"Idempotency-Key": "promote"},
        json=dict(case_result_ids=[failed["id"]], dataset_id=version["dataset_id"], base_version_tag="empty", version_tag="regression"),
    )
    staged = request(
        "POST",
        f"/datasets/{version['dataset_id']}/candidates/stage-from-failure",
        201,
        json=dict(eval_run_id=item["id"], case_result_ids=[failed["id"]]),
    ).json()
    assert len(staged["candidates"]) == 1
    compare = request("GET",f"/projects/{run['project_id']}/compare",params={
        "base_run_id":imported["id"],"target_run_id":item["id"]}).json()
    assert compare["comparability"] == "DIRECT" and compare["newly_failed_cases"]
    new["run"]["model_config_json"] = {"mode":"mock","provider":"external"}
    request("POST","/eval-runs/import",422,json=new)
    assert request("GET","/eval-runs?status=ERROR").json()["items"][0]["failure_reason"] == "EGRESS_DENIED"


def test_mixed_dataset_applicable_metric_denominators(api, tmp_path):
    _, request, run, version, _, _ = api
    report = demo_report(tmp_path, "healthy", run["id"], version["id"])
    expected = {}
    for key in ("Recall@3", "MRR", "ContextPrecision", "ContextRecall", "ToolArgumentAccuracy",
                "MultiTurnConsistency"):
        scores = [case["metric_scores_json"][key] for case in report["cases"]]
        applicable = [Decimal(str(score)) for score in scores if score is not None]
        assert 0 < len(applicable) < len(scores)
        expected[key] = str((sum(applicable) / len(applicable)).quantize(Decimal(".000001")))
    # A missing measurement on a retrieval case invalidates only that metric.
    next(c for c in report["cases"] if c["metric_scores_json"]["MRR"] is not None)["metric_scores_json"]["MRR"] = None
    expected["MRR"] = None
    metrics = request("POST", "/eval-runs/import", 201, json=report).json()["metrics_json"]
    assert {key: metrics[key] for key in expected} == expected


@pytest.mark.parametrize("missing",[False,True])
def test_reconcile_and_waiver(api,tmp_path,missing):
    app,request,original,version,_,jenkins = api
    request("POST",f"/runs/{original['id']}/cancel",202,headers={"Idempotency-Key":"cancel-original"},json={"version_no":original["version_no"]})
    root = f"/projects/{original['project_id']}"
    policy = dict(expected_revision=1,enabled=True,block_warning=False,rules=[RULE | {"threshold":"1.000001"}])
    request("PUT",root+"/quality-gate-policy",json=policy)
    request("PUT",root+"/quality-gate-policy",409,json=policy)
    stages = [dict(key="checkout",enabled=True,parameters={}),dict(key="eval",enabled=True,parameters={"dataset_version_id":version["id"]})]
    blueprint = request("POST",root+"/pipeline-blueprints",201,json=dict(existing_jenkinsfile_mode="GENERATED",expected_revision=1,stages=stages)).json()
    run = request("POST",root+"/runs",202,headers={"Idempotency-Key":"eval"},json={"blueprint_id":blueprint["id"]}).json()
    report = demo_report(tmp_path,"healthy",run["id"],version["id"])
    def handle(req):
        path = req.url.path
        if path.endswith("/artifact/eval_report.json"):
            return httpx.Response(404) if missing else httpx.Response(200,json=report)
        if path.endswith("/7/api/json"):
            return httpx.Response(200,json=dict(building=False,result="SUCCESS",actions=jenkins.actions))
        if path.endswith("wfapi/describe"):
            return httpx.Response(200,json=dict(stages=[dict(name="eval",status="SUCCESS")]))
        return jenkins.handle(req)
    app.state.ci.transport = httpx.MockTransport(handle)
    for _ in range(5):
        reconcile_once(app)
    run_path = f"/runs/{run['id']}"
    decision = request("GET",run_path+"/gate-decision").json()["decision"]
    assert decision["verdict"] == ("ERROR" if missing else "FAIL")
    assert decision["eval_run_id"]
    waiver_path = run_path+"/gate-waiver"
    args = dict(json=dict(reason="  Reviewed by release owner  "),headers={"Idempotency-Key":"waive"})
    if missing:
        assert decision["error_classification"] == "MISSING_REPORT"
        request("POST",waiver_path,409,**args)
    else:
        with app.state.sessions.begin() as db:
            membership = db.scalars(select(WorkspaceMembership).where(WorkspaceMembership.role=="admin")).one()
            membership.role = "operator"
            mid = membership.id
        request("POST",waiver_path,403,**args)
        with app.state.sessions.begin() as db:
            db.get(WorkspaceMembership,mid).role = "admin"
        waiver = request("POST",waiver_path,201,**args).json()
        assert waiver["reason"] == "Reviewed by release owner"
        assert request("GET",run_path).json()["run"]["status"] == "WAIVED"
        assert request("POST",waiver_path,201,**args).json()["id"] == waiver["id"]
        with app.state.sessions() as db:
            assert db.scalar(select(AuditEntry.id).where(AuditEntry.resource_id==waiver["id"]))
