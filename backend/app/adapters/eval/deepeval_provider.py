"""DeepEval EvalProvider (Control Plane planner & raw output normalizer only).

Never executes DeepEval or calls any LLM inside FastAPI (`AGENTS.md` §4).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import ipaddress
import json
from typing import Any
from urllib.parse import urlsplit

from app.adapters.protocols import (
    EngineExecutionPlan,
    EngineExecutionResult,
    EvalEngineSpec,
    EvalProviderId,
    NormalizedEngineCaseResult,
    NormalizedEngineOutput,
)
from app.core.context import AccessContext
from app.core.eval_policy import (
    EgressDenied,
    EvalIngestionError,
    canonical_single_engine_config_hash,
    validate_semver,
)
from app.core.security_guards import resolve_endpoint
from app.domains.evaluations.metric_registry import (
    SUPPORTED_METRICS_BY_ENGINE,
    validate_metric_ownership,
)

from .sut_protocol import SUT_PROTOCOL_CONFIG_KEYS, validate_sut_protocol_config

PINNED_DEEPEVAL_VERSION = "2.6.5"
_UNIT = Decimal("0.000001")
_ALLOWED_CONFIG_KEYS = (
    frozenset({"judge_profile_id", "target_profile_id", "threshold", "sut_url", "timeout_seconds"})
    | SUT_PROTOCOL_CONFIG_KEYS
)
_ALLOWED_SKIP_REASONS = frozenset(
    {
        "REFUSAL_CASE_NOT_APPLICABLE",
        "CONTEXTLESS_REFUSAL_NOT_APPLICABLE",
        "NO_BINARY_RUBRICS_NOT_APPLICABLE",
        "SINGLE_TURN_CASE_NOT_APPLICABLE",
        "NON_AUTHORITATIVE_CASE_NOT_APPLICABLE",
    }
)

DEEPEVAL_METRIC_ALIASES: dict[str, str] = {
    "Faithfulness": "Faithfulness",
    "AnswerRelevancy": "AnswerRelevancy",
    "ContextPrecision": "ContextPrecision",
    "ContextualPrecision": "ContextualPrecision",
    "ContextRecall": "ContextRecall",
    "ContextualRecall": "ContextualRecall",
    "ContextualRelevancy": "ContextualRelevancy",
    "ToolCorrectness": "ToolCorrectness",
    "MultiTurnConsistency": "MultiTurnConsistency",
    "AuthoritativeSemanticCorrectness": "AuthoritativeSemanticCorrectness",
    "BinaryRubricPassRate": "BinaryRubricPassRate",
}


def _quantize_score(raw: Any, metric_name: str) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Invalid boolean score for {metric_name}")
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Non-numeric score for {metric_name}") from None
    if not dec.is_finite() or dec < Decimal("0") or (dec > Decimal("1") and not metric_name.startswith("custom.")):
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Score out of range for {metric_name}")
    return dec.quantize(_UNIT, rounding=ROUND_HALF_EVEN)


def _canonical_deepeval_metric(raw_name: str) -> str:
    clean = raw_name.replace(" ", "")
    if clean in DEEPEVAL_METRIC_ALIASES:
        return DEEPEVAL_METRIC_ALIASES[clean]
    if clean.startswith("custom."):
        return clean
    return f"custom.{clean}"


def _parse_deepeval_case(
    row: Mapping[str, Any],
    expected_hashes: Mapping[str, str],
) -> tuple[NormalizedEngineCaseResult, bool, set[str]]:
    key = row.get("case_key")
    if not isinstance(key, str) or key not in expected_hashes:
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Unexpected DeepEval case_key: {key!r}")
    if "input_hash" in row and row["input_hash"] != expected_hashes[key]:
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"DeepEval input_hash mismatch for '{key}'")

    metrics = row.get("metrics_data", row.get("metricsData"))
    if not isinstance(metrics, list) or not metrics:
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Missing DeepEval metrics_data for '{key}'")

    measured: dict[str, Decimal | None] = {}
    skipped_metrics: set[str] = set()
    errors: list[str] = []
    failed = False
    for entry in metrics:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("name"), str) or not entry["name"].strip():
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Malformed DeepEval metric entry for '{key}'")
        canonical_name = _canonical_deepeval_metric(entry["name"])
        if canonical_name in measured:
            raise EvalIngestionError("METRIC_OWNERSHIP_CONFLICT", f"Duplicate DeepEval metric '{canonical_name}'")
        validate_metric_ownership({"deepeval": [canonical_name]})
        score = _quantize_score(entry.get("score"), canonical_name)
        measured[canonical_name] = score
        if (
            entry.get("skipped") is True
            and entry.get("skip_reason") in _ALLOWED_SKIP_REASONS
            and score is None
            and not entry.get("error")
        ):
            skipped_metrics.add(canonical_name)
            continue
        if entry.get("error") or score is None:
            errors.append(str(entry.get("error") or f"Uncomputable metric {canonical_name}"))
        elif entry.get("success") is False:
            failed = True

    if errors:
        status = "ERROR"
    elif len(skipped_metrics) == len(measured):
        status = "SKIPPED"
    elif failed:
        status = "FAIL"
    else:
        status = "PASS"
    reason = "; ".join(errors) or ("Metric threshold missed" if failed else None)
    return (
        NormalizedEngineCaseResult(
            case_key=key,
            status=status,  # type: ignore[arg-type]
            metric_scores=measured,
            failure_reason=reason,
            external_trace_id=row.get("external_trace_id") if isinstance(row.get("external_trace_id"), str) else None,
        ),
        status == "ERROR",
        skipped_metrics,
    )


def _validate_deepeval_sut_url(url: str, *, allow_remote: bool) -> None:
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid deepeval sut_url")
    try:
        resolved = ipaddress.ip_address(
            resolve_endpoint(url, allow_operator_local=True, allow_benchmark_fakeip=False)
        )
    except ValueError as exc:
        raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Disallowed deepeval sut_url: {exc}") from None
    if not allow_remote and not (resolved.is_loopback or resolved.is_private):
        raise EgressDenied("Remote deepeval sut_url requires allow_external_llm=True")


class DeepEvalProvider:
    """Control Plane planner and normalizer for the DeepEval OSS semantic engine."""

    provider_id: EvalProviderId = "deepeval"
    pinned_version: str = PINNED_DEEPEVAL_VERSION
    supported_metrics: frozenset[str] = SUPPORTED_METRICS_BY_ENGINE["deepeval"]
    requires_llm: bool = True

    def validate_and_plan(
        self,
        spec: EvalEngineSpec,
        *,
        allow_external_llm: bool,
        has_local_llm: bool,
    ) -> EngineExecutionPlan:
        if spec.provider != self.provider_id:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Expected provider '{self.provider_id}'")
        override = validate_semver(spec.version)
        if not allow_external_llm and not has_local_llm:
            raise EgressDenied("DeepEval requires an allowed external LLM or a local LLM profile")

        cfg = dict(spec.config or {})
        unknown_keys = set(cfg.keys()) - _ALLOWED_CONFIG_KEYS
        if unknown_keys:
            raise EvalIngestionError(
                "ENGINE_SCHEMA_MISMATCH",
                f"Unsupported deepeval config keys: {sorted(unknown_keys)}",
            )
        if "threshold" in cfg and cfg["threshold"] is not None:
            _quantize_score(cfg["threshold"], "threshold")
        if "timeout_seconds" in cfg and cfg["timeout_seconds"] is not None:
            ts = cfg["timeout_seconds"]
            if type(ts) is not int or not 1 <= ts <= 300:
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid deepeval timeout_seconds")
        if "sut_url" in cfg and cfg["sut_url"] is not None:
            _validate_deepeval_sut_url(str(cfg["sut_url"]), allow_remote=allow_external_llm)
        validate_sut_protocol_config(cfg, provider=self.provider_id)

        metrics = tuple(dict.fromkeys(spec.metrics)) or ("Faithfulness", "AnswerRelevancy")
        validate_metric_ownership({self.provider_id: metrics})
        resolved = override or self.pinned_version
        return EngineExecutionPlan(
            provider=self.provider_id,
            requested_version=override,
            resolved_version=resolved,
            version_source="user_override" if override is not None else "pinned_default",
            metrics=metrics,
            requires_llm=True,
            config=cfg,
            config_sha256=canonical_single_engine_config_hash(
                self.provider_id, resolved, metrics, cfg
            ),
        )

    def normalize_raw_output(
        self,
        ctx: AccessContext,
        raw: bytes,
        *,
        expected_hashes: Mapping[str, str],
        expected_version: str | None,
    ) -> NormalizedEngineOutput:
        del ctx
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Invalid DeepEval JSON: {exc}") from None
        if not isinstance(payload, Mapping):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "DeepEval output must be a JSON object")

        raw_results = payload.get("results", payload.get("test_results"))
        if not isinstance(raw_results, list):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Missing DeepEval results array")

        raw_ver = payload.get("engine_version") or payload.get("deepeval_version") or self.pinned_version
        if not isinstance(raw_ver, str):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Invalid DeepEval engine_version")
        try:
            validate_semver(raw_ver)
        except ValueError as exc:
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", str(exc)) from None
        if expected_version is not None and raw_ver != expected_version:
            raise EvalIngestionError(
                "ENGINE_VERSION_MISMATCH",
                f"deepeval expected {expected_version}, got {raw_ver}",
            )

        cases: list[NormalizedEngineCaseResult] = []
        seen: set[str] = set()
        buckets: dict[str, list[Decimal | None]] = {}
        skipped_counts: dict[str, int] = {}
        has_error = False
        for row in raw_results:
            if not isinstance(row, Mapping):
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Malformed DeepEval result row")
            norm_case, case_errored, skipped_names = _parse_deepeval_case(row, expected_hashes)
            if norm_case.case_key in seen:
                raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", f"Duplicate case '{norm_case.case_key}'")
            seen.add(norm_case.case_key)
            has_error = has_error or case_errored
            cases.append(norm_case)
            for name, score in norm_case.metric_scores.items():
                if name in skipped_names:
                    buckets.setdefault(name, [])
                    skipped_counts[name] = skipped_counts.get(name, 0) + 1
                else:
                    buckets.setdefault(name, []).append(score)

        if not has_error and seen != set(expected_hashes.keys()):
            raise EvalIngestionError("ENGINE_SCHEMA_MISMATCH", "Incomplete DeepEval case coverage")

        run_metrics: dict[str, Decimal | None] = {}
        for name, values in buckets.items():
            total_seen = len(values) + skipped_counts.get(name, 0)
            if total_seen == len(cases) and values and None not in values:
                non_null = [v for v in values if v is not None]
                run_metrics[name] = (
                    sum(non_null, Decimal("0")) / Decimal(len(non_null))
                ).quantize(_UNIT, rounding=ROUND_HALF_EVEN)
            else:
                run_metrics[name] = None

        cfg_sha = str(
            payload.get("config_sha256")
            or canonical_single_engine_config_hash(self.provider_id, raw_ver, sorted(buckets), {})
        )
        engine = EngineExecutionResult(
            provider=self.provider_id,
            version=raw_ver,
            version_source="user_override" if expected_version is not None else "pinned_default",
            status="ERROR" if has_error else "COMPLETED",
            config_sha256=cfg_sha,
            failure_reason="EVALUATOR_FAILURE" if has_error else None,
        )
        return NormalizedEngineOutput(engine=engine, cases=tuple(cases), run_metrics=run_metrics)
