"""Worker-side DeepEval entry point.

Copy this file and backend/app/adapters/eval/deepeval.py to the project's eval
package. Pass bound (case_key, input_hash, LLMTestCase) tuples and a lazy
metric factory, e.g. lambda: [FaithfulnessMetric(model=judge)]. Set
judge_configured from the worker configuration before constructing any judge.
"""
import os
from pathlib import Path

from .deepeval import normalize_deepeval_output


def run_evaluation(run, bound_cases, make_metrics, *, judge_configured, output="eval_report.json"):
    allowed = os.environ.get("AOF_ALLOW_EXTERNAL_LLM", "false").lower() == "true"
    results = []
    if allowed and judge_configured:
        try:
            metrics = make_metrics()
        except (ValueError, RuntimeError, OSError):
            judge_configured = False
        if judge_configured:
            for key, input_hash, test_case in bound_cases:
                measured = []
                for metric in metrics:
                    try:
                        metric.measure(test_case)
                        measured.append(dict(name=metric.__name__, score=metric.score,
                                             success=metric.is_successful(), error=metric.error))
                    except (ValueError, RuntimeError, OSError) as exc:
                        measured.append(dict(name=metric.__name__, score=None, success=False,
                                             error=type(exc).__name__))
                results.append(dict(case_key=key, input_hash=input_hash, metrics_data=measured))
    payload = normalize_deepeval_output(run, results, judge_configured=judge_configured,
                                        allow_external_llm=allowed)
    Path(output).write_bytes(payload)
