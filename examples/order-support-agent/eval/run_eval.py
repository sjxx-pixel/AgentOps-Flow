"""Evaluate the demo over in-process or live HTTP and emit a version 1 report."""

import argparse
import hashlib
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from fastapi.testclient import TestClient

from app.main import ChatOutput, create_app

from .metrics import METRICS, score

EVALUATOR_VERSION = "1.0.0"
CASE_KEYS = {
    "case_key",
    "category",
    "tags_json",
    "is_critical",
    "input_json",
    "expected_output_json",
    "expected_tools_json",
    "expected_contexts_json",
}
OPTIONAL_CASE_KEYS = {"requires_authoritative_verification"}
UNIT = Decimal("0.000001")
MAX_BYTES = 32 * 1024 * 1024


def canonical(value: Any) -> str:
    """Encode JSON using RFC 8785 key ordering and binary64 number formatting."""
    if isinstance(value, dict):
        pairs = (
            canonical(key) + ":" + canonical(value[key])
            for key in sorted(value, key=lambda key: key.encode("utf-16-be"))
        )
        return "{" + ",".join(pairs) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(canonical, value)) + "]"
    if type(value) in (int, float):
        if type(value) is int and abs(value) > 2**53 - 1:
            raise ValueError("JSON integer exceeds the interoperable range")
        if value == 0:
            return "0"
        number = json.dumps(value, allow_nan=False)
        if "e" in number:
            coefficient, exponent = number.split("e")
            if 1e-6 <= abs(value) < 1e21:
                return format(Decimal(number), "f")
            return f"{coefficient}e{int(exponent):+d}"
        return number.removesuffix(".0")
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def decimal_text(value: Decimal | None) -> str | None:
    return format(value.quantize(UNIT), "f") if value is not None else None


def score_text(metrics: dict) -> dict[str, str | None]:
    return {name: decimal_text(value) for name, value in metrics.items()}


def unique_object(pairs: list[tuple]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def read_dataset(path: Path) -> list[dict]:
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Dataset exceeds 32 MiB")
    cases = [
        json.loads(line, object_pairs_hook=unique_object)
        for line in raw.decode("utf-8").split("\n")
        if line.strip()
    ]
    if len(cases) > 10_000:
        raise ValueError("Dataset exceeds 10,000 cases")
    seen = set()
    for case in cases:
        if (
            not isinstance(case, dict)
            or not CASE_KEYS.issubset(case.keys())
            or not (case.keys() <= (CASE_KEYS | OPTIONAL_CASE_KEYS))
        ):
            raise ValueError("Invalid Eval Case fields")
        key = case["case_key"]
        if not isinstance(key, str) or not key.strip() or len(key) > 160 or key in seen:
            raise ValueError("Invalid or duplicate case_key")
        seen.add(key)
        digest(case)
    return cases


def execute_case(
    client: httpx.Client | TestClient, case: dict
) -> tuple[dict, ChatOutput | None]:
    result = {
        "case_key": case["case_key"],
        "input_hash": digest(case["input_json"]),
        "actual_output_artifact_id": None,
        "metric_scores_json": dict.fromkeys(METRICS),
        "actual_tools_json": None,
        "latency_ms": None,
        "tokens": None,
        "cost_usd": None,
        "evidence_json": None,
        "failure_reason": None,
        "status": "ERROR",
    }
    try:
        response = client.post(
            "/chat", json=case["input_json"], headers={"X-Demo-Require-Mock": "1"}
        )
        if not 200 <= response.status_code < 300:
            raise ValueError(f"Agent returned HTTP {response.status_code}")
        answer = ChatOutput.model_validate_json(response.content)
        if answer.model_mode != "mock":
            raise ValueError("Response did not confirm mock mode")
        metrics = score(case, answer)
        failed = [
            name for name, value in metrics.items() if value is not None and value < 1
        ]
        usage = answer.usage
        latency = Decimal(str(usage.latency_ms))
        if not latency.is_finite() or not 0 <= latency <= Decimal("999999.999999"):
            raise ValueError("Invalid reported latency")
        counts = (usage.prompt_tokens, usage.completion_tokens)
        if any(count is not None and count < 0 for count in counts):
            raise ValueError("Invalid reported token counts")
        result.update(
            status="FAIL" if failed else "PASS",
            failure_reason="Rubric checks missed: " + ", ".join(failed)
            if failed
            else None,
            metric_scores_json=score_text(metrics),
            actual_tools_json=[
                call.model_dump(mode="json") for call in answer.tool_calls
            ],
            latency_ms=decimal_text(latency),
            tokens=sum(count for count in counts if count is not None)
            if None not in counts
            else None,
            evidence_json={
                "actual_intent": answer.intent,
                "retrieved_doc_ids": [
                    context.doc_id for context in answer.retrieved_contexts
                ],
                "safety_passed": answer.safety_passed,
            },
        )
        return result, answer
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
        result["failure_reason"] = (
            f"Case could not be evaluated ({type(exc).__name__})."
        )
        return result, None


def mean(values: list[Decimal]) -> Decimal | None:
    return sum(values, Decimal(0)) / len(values) if values else None


def total_tokens(answers: list[ChatOutput | None], field: str) -> int | None:
    values = [getattr(answer.usage, field) if answer else None for answer in answers]
    return (
        sum(value for value in values if value is not None)
        if values and None not in values
        else None
    )


def sampling() -> tuple[int, int]:
    concurrency = int(os.getenv("AOF_EVAL_CONCURRENCY", "1"))
    trials = int(os.getenv("AOF_EVAL_TRIALS", "1"))
    if not 1 <= concurrency <= 16 or not 1 <= trials <= 5:
        raise ValueError("Invalid evaluation sampling configuration")
    return concurrency, trials


def combine_trials(rows: list[dict]) -> dict:
    """Keep the demo runnable from a standalone checkout."""
    if len(rows) == 1:
        return rows[0]
    result = min(
        rows, key=lambda r: ("ERROR", "FAIL", "PASS").index(r["status"])
    ).copy()
    samples = [
        dict(
            trial_index=index,
            status=r["status"],
            metric_scores_json=r["metric_scores_json"],
            failure_reason=r["failure_reason"],
        )
        for index, r in enumerate(rows, 1)
    ]
    result["evidence_json"] = {**(result["evidence_json"] or {}), "aof_trials": samples}
    scores: dict[str, str | None] = {}
    for name in METRICS:
        values = [
            Decimal(v) for r in rows if (v := r["metric_scores_json"][name]) is not None
        ]
        scores[name] = (
            str(
                (sum(values, Decimal(0)) / len(values)).quantize(
                    Decimal("0.000001"), rounding=ROUND_HALF_EVEN
                )
            )
            if values
            else None
        )
    result["metric_scores_json"] = scores
    latencies = [Decimal(r["latency_ms"]) for r in rows if r["latency_ms"] is not None]
    result["latency_ms"] = (
        decimal_text(mean(latencies)) if len(latencies) == len(rows) else None
    )
    tokens = [r["tokens"] for r in rows]
    result["tokens"] = sum(tokens) if None not in tokens else None
    return result


def build_report(args: argparse.Namespace) -> dict:
    batches: list[list[tuple[dict, ChatOutput | None]]] = []
    concurrency, trials = sampling()
    failure = None
    try:
        cases = read_dataset(args.dataset)
        if not cases:
            raise ValueError("Empty dataset")
        with ExitStack() as stack:
            client: httpx.Client | TestClient
            if args.base_url:
                client = stack.enter_context(
                    httpx.Client(base_url=args.base_url, timeout=15.0, trust_env=False)
                )
            else:
                client = stack.enter_context(
                    TestClient(create_app(), raise_server_exceptions=False)
                )

            def evaluate_case(case: dict) -> list[tuple[dict, ChatOutput | None]]:
                return [execute_case(client, case) for _ in range(trials)]

            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                batches = list(
                    pool.map(evaluate_case, sorted(cases, key=lambda c: c["case_key"]))
                )
        if any(answer is None for batch in batches for _, answer in batch):
            failure = "One or more Eval Cases could not be evaluated."
    except (OSError, ValueError):
        failure = "Eval Dataset is empty, unreadable, or invalid."

    results = [combine_trials([row for row, _ in batch]) for batch in batches]
    answers = [answer for batch in batches for _, answer in batch]
    # Aggregate the exact six-place scores sent to the importer.
    aggregates = {
        name: mean(
            [
                Decimal(value)
                for result in results
                if (value := result["metric_scores_json"][name]) is not None
            ]
        )
        for name in METRICS
    }
    latencies = sorted(
        Decimal(result["latency_ms"])
        for batch in batches
        for result, _ in batch
        if result["latency_ms"] is not None
    )
    config = {
        "evaluator_type": "order-support-deterministic",
        "evaluator_version": EVALUATOR_VERSION,
        "model_config_json": {"mode": "mock"},
        "prompt_version": None,
        "total_trials": trials,
        "metrics": list(METRICS),
    }
    run = {
        "pipeline_run_id": args.pipeline_run_id,
        "commit_sha": args.commit_sha,
        "dataset_version_id": args.dataset_version_id,
        "prompt_version": config["prompt_version"],
        "evaluator_type": config["evaluator_type"],
        "evaluator_version": EVALUATOR_VERSION,
        "eval_config_hash": digest(config),
        "model_config_json": config["model_config_json"],
        "env_fingerprint_json": {
            "aof_sampling": dict(
                version=1,
                aggregation_policy="strict-v1",
                total_trials=trials,
                eval_concurrency=concurrency,
            )
        }
        if trials > 1
        else None,
        "trial_index": 1,
        "total_trials": trials,
        "metrics_json": score_text(aggregates),
        "p50_latency_ms": decimal_text(latencies[(len(latencies) * 50 + 99) // 100 - 1])
        if latencies
        else None,
        "p95_latency_ms": decimal_text(latencies[(len(latencies) * 95 + 99) // 100 - 1])
        if latencies
        else None,
        "prompt_tokens": total_tokens(answers, "prompt_tokens"),
        "completion_tokens": total_tokens(answers, "completion_tokens"),
        "estimated_cost_usd": None,
        "status": "ERROR" if failure else "COMPLETED",
        "failure_reason": failure,
    }
    return {"schema_version": 1, "run": run, "cases": results}


def uuid_arg(value: str) -> str:
    try:
        if str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected a canonical UUID")


def sha_arg(value: str) -> str:
    if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value):
        return value
    raise argparse.ArgumentTypeError("expected a full lowercase Git SHA")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pipeline-run-id", type=uuid_arg, required=True)
    parser.add_argument("--dataset-version-id", type=uuid_arg, required=True)
    parser.add_argument("--commit-sha", type=sha_arg)
    parser.add_argument("--base-url", help="Base URL of an existing mock HTTP Agent")
    args = parser.parse_args()
    report = build_report(args)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return int(report["run"]["status"] == "ERROR")


if __name__ == "__main__":
    raise SystemExit(main())
