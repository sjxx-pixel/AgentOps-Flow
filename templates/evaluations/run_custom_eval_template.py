"""Emit a Unified Evaluation Result using a deterministic ExactMatch example.

Supply a JSON array of bound cases with case_key, input_hash, input, and
expected_output. The last two fields are strings for this starter evaluator.
Use the scheduled Dataset Version's input hashes and evaluator config hash.
Replace evaluate() and the metric mapping with your evaluator's logic.
"""

import argparse
import json
import re
from decimal import Decimal
from pathlib import Path
from uuid import UUID


def evaluate(text: str) -> str:
    return text.strip()


def sha256_hex(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise argparse.ArgumentTypeError("expected a lowercase SHA-256 hash")
    return value


def git_sha(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value):
        raise argparse.ArgumentTypeError("expected a full lowercase Git SHA")
    return value


def case_result(case: dict) -> dict:
    matched = evaluate(case["input"]) == case["expected_output"]
    return {
        "case_key": case["case_key"],
        "input_hash": case["input_hash"],
        "status": "PASS" if matched else "FAIL",
        "actual_output_artifact_id": None,
        "metric_scores_json": {"ExactMatch": "1" if matched else "0"},
        "actual_tools_json": None,
        "latency_ms": None,
        "tokens": None,
        "cost_usd": None,
        "failure_reason": None if matched else "Output differed from expected text",
        "evidence_json": None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--pipeline-run-id", type=UUID, required=True)
    parser.add_argument("--dataset-version-id", type=UUID, required=True)
    parser.add_argument("--eval-config-hash", type=sha256_hex, required=True)
    parser.add_argument("--commit-sha", type=git_sha)
    parser.add_argument("--trial-index", type=int, default=1)
    parser.add_argument("--total-trials", type=int, default=1)
    parser.add_argument("--output", type=Path, default=Path("eval_report.json"))
    args = parser.parse_args()

    if not 1 <= args.trial_index <= args.total_trials:
        parser.error("expected 1 <= trial-index <= total-trials")
    dataset = json.loads(args.cases.read_text(encoding="utf-8"))
    if not isinstance(dataset, list) or len(dataset) > 10_000:
        parser.error("expected a JSON array of up to 10,000 bound cases")

    keys: set[str] = set()
    results: list[dict] = []
    for case in dataset:
        fields = ("case_key", "input_hash", "input", "expected_output")
        if not isinstance(case, dict) or not all(
            isinstance(case.get(f), str) for f in fields
        ):
            parser.error(
                "each case requires string case_key, input_hash, input and expected_output"
            )
        key = case["case_key"]
        if not key.strip() or len(key) > 160 or key in keys:
            parser.error(
                "case keys must be non-blank, at most 160 characters, and unique"
            )
        if not re.fullmatch(r"[0-9a-f]{64}", case["input_hash"]):
            parser.error(
                "each case requires the scheduled lowercase SHA-256 input hash"
            )
        keys.add(key)
        results.append(case_result(case))

    passed = sum(result["status"] == "PASS" for result in results)
    mean = f"{Decimal(passed) / len(results):.6f}" if results else None
    report = {
        "schema_version": 1,
        "run": {
            "pipeline_run_id": str(args.pipeline_run_id),
            "commit_sha": args.commit_sha,
            "dataset_version_id": str(args.dataset_version_id),
            "prompt_version": None,
            "evaluator_type": "custom",
            "evaluator_version": "1.0.0",
            "eval_config_hash": args.eval_config_hash,
            "model_config_json": None,
            "env_fingerprint_json": None,
            "trial_index": args.trial_index,
            "total_trials": args.total_trials,
            "metrics_json": {"ExactMatch": mean},
            "p50_latency_ms": None,
            "p95_latency_ms": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "estimated_cost_usd": None,
            "status": "COMPLETED" if results else "ERROR",
            "failure_reason": None if results else "Dataset is empty",
        },
        "cases": results,
    }
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
