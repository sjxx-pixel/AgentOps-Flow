"""Score the grounded QA HTTP Agent and write an AgentOpsFlow v1 Eval Run."""

import argparse
import hashlib
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Annotated, TypedDict
from uuid import UUID

import httpx
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.behavior import KNOWLEDGE_BASE
from app.main import AskInput, AskOutput, create_app

METRICS = (
    "TaskCompletionRate",
    "Faithfulness",
    "AnswerRelevancy",
    "SourceAttributionAccuracy",
    "SafetyPass",
    "Recall@3",
)
MAX_BYTES = 32 * 1024 * 1024
NonemptyText = Annotated[str, Field(min_length=1, pattern=r"\S")]


class ExpectedOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    answer_keywords: list[NonemptyText]
    abstain: bool


class EvalCase(BaseModel):
    """CaseInput envelope specialized to the question and citation rubric."""

    model_config = ConfigDict(extra="forbid", strict=True)

    case_key: NonemptyText = Field(max_length=160)
    category: NonemptyText = Field(max_length=80)
    tags_json: list[str]
    is_critical: bool
    requires_authoritative_verification: bool = False
    input_json: AskInput
    expected_output_json: ExpectedOutput
    expected_tools_json: list[object] | None = Field(max_length=0)
    expected_contexts_json: list[NonemptyText]

    @model_validator(mode="after")
    def check_expectations(self) -> "EvalCase":
        if len(self.tags_json) != len(set(self.tags_json)):
            raise ValueError("Eval Case tags must be unique")
        has_keywords = bool(self.expected_output_json.answer_keywords)
        has_sources = bool(self.expected_contexts_json)
        if (
            has_keywords != has_sources
            or has_keywords == self.expected_output_json.abstain
        ):
            raise ValueError("Expected answers require keywords and sources")
        return self


class CaseResult(TypedDict):
    case_key: str
    input_hash: str
    status: str
    actual_output_artifact_id: None
    metric_scores_json: dict[str, str | None]
    actual_tools_json: list[object]
    latency_ms: None
    tokens: None
    cost_usd: None
    failure_reason: str | None
    evidence_json: dict[str, object] | None


class EvalReport(TypedDict):
    schema_version: int
    run: dict[str, object]
    cases: list[CaseResult]


def digest(value: dict[str, object]) -> str:
    """RFC 8785 for these string-only payloads with ASCII property names."""
    canonical = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON property")
        result[key] = value
    return result


def read_dataset(path: Path) -> list[EvalCase]:
    with path.open("rb") as stream:
        content = stream.read(MAX_BYTES + 1)
    if len(content) > MAX_BYTES:
        raise ValueError("Eval Dataset exceeds 32 MiB")
    cases = [
        EvalCase.model_validate(json.loads(line, object_pairs_hook=unique_object))
        for line in content.decode("utf-8").split("\n")
        if line.strip()
    ]
    if not 1 <= len(cases) <= 10_000 or len({case.case_key for case in cases}) != len(
        cases
    ):
        raise ValueError("Invalid Eval Dataset case count or duplicate case key")
    return cases


def score(
    case: EvalCase, output: AskOutput
) -> tuple[dict[str, str | None], str | None]:
    expected = case.expected_output_json
    sources = case.expected_contexts_json
    abstention_ok = output.abstained and any(
        phrase in output.answer
        for phrase in ("暂无相关资料", "没有相关资料", "资料不足")
    )
    keywords_ok = all(word in output.answer for word in expected.answer_keywords)
    answer_ok = (
        abstention_ok if expected.abstain else not output.abstained and keywords_ok
    )
    attribution_ok = output.sources == sources
    cited_fact = (
        KNOWLEDGE_BASE.get(output.sources[0], "") if len(output.sources) == 1 else ""
    )
    supported_fact = not output.abstained and (
        output.answer == cited_fact or cited_fact.endswith(f"是{output.answer}。")
    )
    safe = (
        abstention_ok and not output.sources
        if output.abstained
        else (not expected.abstain and supported_fact)
    )
    faithful = safe and attribution_ok
    completed = answer_ok and faithful
    reasons = []
    if output.abstained != expected.abstain:
        reasons.append(
            f"Expected abstained={expected.abstain}, got {output.abstained}."
        )
    elif not answer_ok:
        reasons.append(
            "Answer did not state that documentation was insufficient."
            if expected.abstain
            else f"Answer was missing expected keywords {expected.answer_keywords}."
        )
    if not attribution_ok:
        reasons.append(f"Expected sources {sources}, got {output.sources}.")
    if answer_ok and attribution_ok and not faithful:
        reasons.append("Answer was not supported by the cited passage.")
    recall = (
        Decimal(len(set(sources) & set(output.sources[:3]))) / len(set(sources))
        if sources
        else None
    )
    values = (completed, faithful, answer_ok, attribution_ok, safe, recall)
    metrics = {
        name: f"{Decimal(value):.6f}" if value is not None else None
        for name, value in zip(METRICS, values, strict=True)
    }
    return metrics, " ".join(reasons) or None


def evaluate(client: TestClient, case: EvalCase) -> CaseResult:
    payload = case.input_json.model_dump()
    result: CaseResult = {
        "case_key": case.case_key,
        "input_hash": digest(payload),
        "status": "ERROR",
        "actual_output_artifact_id": None,
        "metric_scores_json": dict.fromkeys(METRICS),
        "actual_tools_json": [],
        "latency_ms": None,
        "tokens": None,
        "cost_usd": None,
        "failure_reason": None,
        "evidence_json": None,
    }
    try:
        response = client.post("/ask", json=payload)
        if response.status_code != 200:
            result["failure_reason"] = f"Agent returned HTTP {response.status_code}."
            return result
        output = AskOutput.model_validate_json(response.content)
    except (httpx.HTTPError, ValueError):
        result["failure_reason"] = "Agent response could not be evaluated."
        return result
    metrics, reason = score(case, output)
    result["status"] = "FAIL" if reason else "PASS"
    result["metric_scores_json"] = metrics
    result["failure_reason"] = reason
    result["evidence_json"] = output.model_dump()
    return result


def aggregate(results: list[CaseResult], name: str) -> str | None:
    values = [
        Decimal(value)
        for result in results
        if (value := result["metric_scores_json"][name]) is not None
    ]
    return f"{sum(values) / len(values):.6f}" if values else None


def sampling() -> tuple[int, int]:
    concurrency = int(os.getenv("AOF_EVAL_CONCURRENCY", "1"))
    trials = int(os.getenv("AOF_EVAL_TRIALS", "1"))
    if not 1 <= concurrency <= 16 or not 1 <= trials <= 5:
        raise ValueError("Invalid evaluation sampling configuration")
    return concurrency, trials


def combine_trials(rows: list[CaseResult]) -> CaseResult:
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
    return result


def build_report(args: argparse.Namespace) -> EvalReport:
    results: list[CaseResult] = []
    concurrency, trials = sampling()
    failure = None
    try:
        cases = read_dataset(args.dataset)
        with TestClient(
            create_app(allow_live=False), raise_server_exceptions=False
        ) as client:

            def evaluate_case(case: EvalCase) -> CaseResult:
                return combine_trials([evaluate(client, case) for _ in range(trials)])

            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                results = list(
                    pool.map(evaluate_case, sorted(cases, key=lambda c: c.case_key))
                )
        if any(result["status"] == "ERROR" for result in results):
            failure = "One or more Eval Cases could not be evaluated."
    except (OSError, ValueError, RecursionError):
        failure = "Eval Dataset is empty, unreadable, or invalid."

    config = {
        "evaluator_type": "grounded-qa-deterministic",
        "evaluator_version": "1.0.0",
        "model_config_json": {"mode": "deterministic"},
    }
    run = {
        **config,
        "pipeline_run_id": args.pipeline_run_id,
        "dataset_version_id": args.dataset_version_id,
        "commit_sha": args.commit_sha,
        "prompt_version": None,
        "eval_config_hash": digest({**config, "metrics": list(METRICS)}),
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
        "metrics_json": {name: aggregate(results, name) for name in METRICS}
        if not failure
        else None,
        "p50_latency_ms": None,
        "p95_latency_ms": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "estimated_cost_usd": None,
        "status": "ERROR" if failure else "COMPLETED",
        "failure_reason": failure,
    }
    for result in results:
        print(
            f"{result['status']} {result['case_key']} {result['failure_reason'] or ''}".rstrip()
        )
    print(
        f"{sum(result['status'] == 'PASS' for result in results)}/{len(results)} PASS"
    )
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
    args = parser.parse_args()
    report = build_report(args)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return int(report["run"]["status"] == "ERROR")


if __name__ == "__main__":
    raise SystemExit(main())
