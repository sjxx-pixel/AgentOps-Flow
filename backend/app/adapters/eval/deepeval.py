"""Convert DeepEval test results annotated with the scheduled case identity."""
import json
from decimal import Decimal


NAMES = {"Faithfulness": "Faithfulness", "AnswerRelevancy": "AnswerRelevancy",
         "MultiTurnConsistency": "MultiTurnConsistency",
         "SourceAttributionAccuracy": "SourceAttributionAccuracy",
         "ContextualPrecision": "ContextPrecision", "ContextualRecall": "ContextRecall",
         "ContextPrecision": "ContextPrecision", "ContextRecall": "ContextRecall"}


def normalize_deepeval_output(run, results, *, judge_configured=True, allow_external_llm=True):
    run = dict(run)
    cases = []
    scores = {}
    if not judge_configured or not allow_external_llm:
        reason = "MODEL_UNAVAILABLE" if allow_external_llm else "EGRESS_DENIED"
        run.update(status="ERROR", failure_reason=reason, metrics_json=None,
                   model_config_json={"requested_model":run.get("model_config_json"),"judge_invoked":False})
    else:
        for result in results:
            measured = {}
            errors = []
            failed = False
            metrics = result.get("metrics_data",result.get("metricsData"))
            if not metrics:
                errors.append("Missing DeepEval metric results")
            for metric in metrics or (): 
                clean_name = metric["name"].replace(" ", "")
                name = NAMES.get(clean_name, f"custom.{clean_name}")
                score = metric.get("score")
                measured[name] = None if score is None else format(Decimal(str(score)).quantize(Decimal(".000001")), "f")
                scores.setdefault(name, []).append(measured[name])
                if metric.get("error") or score is None:
                    errors.append(metric.get("error") or "Uncomputable metric")
                failed |= metric.get("success") is False
            status = "ERROR" if errors else "FAIL" if failed else "PASS"
            cases.append(dict(case_key=result["case_key"],input_hash=result["input_hash"],status=status,
                metric_scores_json=measured,actual_output_artifact_id=None,actual_tools_json=None,
                latency_ms=None,tokens=None,cost_usd=None,evidence_json=None,
                failure_reason="; ".join(errors) or ("Metric threshold missed" if failed else None)))
        aggregates = {k: format((sum(map(Decimal,v))/len(v)).quantize(Decimal(".000001")), "f")
                      if len(v) == len(cases) and None not in v else None for k,v in scores.items()}
        broken = any(c["status"] == "ERROR" for c in cases)
        run.update(status="ERROR" if broken else "COMPLETED", metrics_json=aggregates,
                   failure_reason="EVALUATOR_FAILURE" if broken else None)
    return json.dumps(dict(schema_version=1, run=run, cases=cases), allow_nan=False).encode()
