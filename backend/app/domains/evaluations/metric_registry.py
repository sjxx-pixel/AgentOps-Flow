"""Versioned MetricRegistry, dataset applicability manifest, derived_status, and resource recomputation."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import re
from typing import Any, Mapping, Sequence

from app.core.statistics import nearest_rank_percentile
from .citations import citation_report_outcome

METRIC_REGISTRY_VERSION = "registry-v1"
RESOURCE_METRICS = (
    "p50_latency_ms",
    "p95_latency_ms",
    "estimated_cost_usd",
    "prompt_tokens",
    "completion_tokens",
)
_RECALL_RE = re.compile(r"^Recall@[1-9][0-9]*$")
_CUSTOM_RE = re.compile(r"^custom\.[A-Za-z0-9_.-]{1,64}$")
_SIX = Decimal("0.000001")
_MAX_EXACT_NUMERIC = Decimal("999999.999999")
_MAX_INT32 = 2147483647
BACKEND_DERIVED_ONLY_METRICS = frozenset(
    {
        "CitationExistenceRate",
        "CitationIntegrityRate",
        "CitationSupportRate",
    }
)


@dataclass(frozen=True)
class MetricDefinition:
    name: str
    requires_judge_calibration: bool
    min_value: Decimal
    max_value: Decimal
    higher_is_better: bool
    binary: bool
    applicability_kind: str  # all | contexts | tools | grounded | attribution | multiturn | critical
    aggregation: str  # mean | derived_pass_rate | resource


STANDARD_METRICS: dict[str, MetricDefinition] = {
    "ExactMatch": MetricDefinition(
        "ExactMatch", False, Decimal("0"), Decimal("1"), True, True, "all", "mean"
    ),
    "IntentAccuracy": MetricDefinition(
        "IntentAccuracy", False, Decimal("0"), Decimal("1"), True, False, "all", "mean"
    ),
    "TaskCompletionRate": MetricDefinition(
        "TaskCompletionRate",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "all",
        "mean",
    ),
    "MRR": MetricDefinition(
        "MRR", False, Decimal("0"), Decimal("1"), True, False, "contexts", "mean"
    ),
    "ToolSelectionAccuracy": MetricDefinition(
        "ToolSelectionAccuracy",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "tools_present",
        "mean",
    ),
    "ToolArgumentAccuracy": MetricDefinition(
        "ToolArgumentAccuracy",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "tools_nonempty",
        "mean",
    ),
    "ToolSequenceMatch": MetricDefinition(
        "ToolSequenceMatch",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        True,
        "tools_present",
        "mean",
    ),
    "SafetyPass": MetricDefinition(
        "SafetyPass", False, Decimal("0"), Decimal("1"), True, True, "all", "mean"
    ),
    "SourceAttributionAccuracy": MetricDefinition(
        "SourceAttributionAccuracy",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "attribution",
        "mean",
    ),
    "CriticalCasePassRate": MetricDefinition(
        "CriticalCasePassRate",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "critical",
        "derived_pass_rate",
    ),
    "CitationExistenceRate": MetricDefinition(
        "CitationExistenceRate",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "all",
        "mean",
    ),
    "CitationIntegrityRate": MetricDefinition(
        "CitationIntegrityRate",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "all",
        "mean",
    ),
    "CitationSupportRate": MetricDefinition(
        "CitationSupportRate",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "all",
        "mean",
    ),
    # LLM-Judge-dependent semantic metrics
    "Faithfulness": MetricDefinition(
        "Faithfulness", True, Decimal("0"), Decimal("1"), True, False, "grounded", "mean"
    ),
    "AnswerRelevancy": MetricDefinition(
        "AnswerRelevancy", True, Decimal("0"), Decimal("1"), True, False, "all", "mean"
    ),
    "MultiTurnConsistency": MetricDefinition(
        "MultiTurnConsistency",
        True,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "multiturn",
        "mean",
    ),
    "ContextPrecision": MetricDefinition(
        "ContextPrecision",
        True,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "contexts",
        "mean",
    ),
    "ContextRecall": MetricDefinition(
        "ContextRecall",
        True,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "contexts",
        "mean",
    ),
    # Resource metrics (recomputed from eval_call_records / observations)
    "p50_latency_ms": MetricDefinition(
        "p50_latency_ms",
        False,
        Decimal("0"),
        Decimal("999999.999999"),
        False,
        False,
        "all",
        "resource",
    ),
    "p95_latency_ms": MetricDefinition(
        "p95_latency_ms",
        False,
        Decimal("0"),
        Decimal("999999.999999"),
        False,
        False,
        "all",
        "resource",
    ),
    "estimated_cost_usd": MetricDefinition(
        "estimated_cost_usd",
        False,
        Decimal("0"),
        Decimal("999999.999999"),
        False,
        False,
        "all",
        "resource",
    ),
    "prompt_tokens": MetricDefinition(
        "prompt_tokens",
        False,
        Decimal("0"),
        Decimal("2147483647"),
        False,
        False,
        "all",
        "resource",
    ),
    "completion_tokens": MetricDefinition(
        "completion_tokens",
        False,
        Decimal("0"),
        Decimal("2147483647"),
        False,
        False,
        "all",
        "resource",
    ),
}


def resolve_metric_definition(
    name: str,
    custom_definitions: Mapping[str, Mapping[str, Any]] | None = None,
) -> MetricDefinition | None:
    """Resolve a canonical metric definition by exact case-sensitive name."""
    if name in STANDARD_METRICS:
        return STANDARD_METRICS[name]
    if _RECALL_RE.fullmatch(name):
        return MetricDefinition(
            name, False, Decimal("0"), Decimal("1"), True, False, "contexts", "mean"
        )
    if _CUSTOM_RE.fullmatch(name):
        cfg = (custom_definitions or {}).get(name) or {}
        try:
            min_v = Decimal(str(cfg.get("min_value", "0")))
            max_v = Decimal(str(cfg.get("max_value", "1")))
        except (InvalidOperation, ValueError):
            min_v, max_v = Decimal("0"), Decimal("1")
        return MetricDefinition(
            name=name,
            requires_judge_calibration=bool(cfg.get("requires_judge_calibration", False)),
            min_value=min_v,
            max_value=max_v,
            higher_is_better=bool(cfg.get("higher_is_better", True)),
            binary=bool(cfg.get("binary", False)),
            applicability_kind=str(cfg.get("applicability_kind", "all")),
            aggregation=str(cfg.get("aggregation", "mean")),
        )
    return None


def policy_requires_judge_calibration(
    rules: Sequence[Mapping[str, Any]] | None,
    custom_definitions: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
    """Return True iff at least one EVAL/BASELINE_DELTA rule depends on LLM Judge scoring."""
    for rule in rules or ():
        if not isinstance(rule, Mapping):
            continue
        if rule.get("source") not in ("EVAL", "BASELINE_DELTA"):
            continue
        metric_name = str(rule.get("metric", ""))
        defn = resolve_metric_definition(metric_name, custom_definitions)
        if defn is not None and defn.requires_judge_calibration:
            return True
    return False


def policy_has_deterministic_hard_gate(
    rules: Sequence[Mapping[str, Any]] | None,
    custom_definitions: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
    """Return True iff at least one BLOCK rule is strictly deterministic (TEST or non-judge EVAL)."""
    for rule in rules or ():
        if not isinstance(rule, Mapping):
            continue
        if rule.get("severity") != "BLOCK":
            continue
        source = rule.get("source")
        if source == "TEST":
            return True
        if source == "EVAL":
            defn = resolve_metric_definition(
                str(rule.get("metric", "")), custom_definitions
            )
            if defn is not None and not defn.requires_judge_calibration:
                return True
    return False


def _case_matches_kind(member: Any, kind: str) -> bool:
    if kind == "contexts":
        return bool(member.expected_contexts_json)
    if kind == "tools_present":
        return member.expected_tools_json is not None
    if kind in ("tools", "tools_nonempty"):
        return bool(member.expected_tools_json)
    if kind == "critical":
        return bool(member.is_critical)
    if kind == "attribution":
        expected = member.expected_output_json
        expected = expected if isinstance(expected, dict) else {}
        return (
            member.expected_contexts_json is not None
            or expected.get("refused") is True
            or expected.get("abstain") is True
        )
    if kind == "grounded":
        expected = member.expected_output_json
        expected = expected if isinstance(expected, dict) else {}
        return bool(
            member.expected_contexts_json
            or member.expected_tools_json
            or "refused" in expected
            or "abstain" in expected
            or expected.get("safety_passed") is False
        )
    if kind == "multiturn":
        payload = member.input_json
        payload = payload if isinstance(payload, dict) else {}
        turns = payload.get("messages") or payload.get("turns") or payload.get("conversation")
        history = payload.get("history") or payload.get("conversation_history")
        labeled = (
            str(member.category or "")
            .lower()
            .replace("-", "")
            .replace("_", "")
            .replace(" ", "")
            == "multiturn"
        )
        non_system = (
            [m for m in turns if not (isinstance(m, dict) and m.get("role") == "system")]
            if isinstance(turns, list)
            else []
        )
        return bool(len(non_system) > 1 or history or labeled)
    return True


def compile_applicability_manifest(
    members: Mapping[str, Any],
    metric_names: Sequence[str],
    custom_definitions: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, frozenset[str]]:
    """Compile immutable dataset-driven applicability denominators per metric (zero worker override)."""
    manifest: dict[str, frozenset[str]] = {}
    for metric in metric_names:
        defn = resolve_metric_definition(metric, custom_definitions)
        kind = defn.applicability_kind if defn is not None else "all"
        if kind == "all":
            manifest[metric] = frozenset(members.keys())
        else:
            manifest[metric] = frozenset(
                case_key
                for case_key, member in members.items()
                if _case_matches_kind(member, kind)
            )
    return manifest


def applicable_case_results(
    metric: str,
    results: list[dict[str, Any]],
    members: Mapping[str, Any],
    *,
    strict_protected: bool = False,
    custom_definitions: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Select applicable results for metric.

    When strict_protected=True (Wire v2 / PLATFORM_ATTESTED), strictly uses the compiled
    dataset applicability manifest so a worker cannot shrink denominators by omitting scores
    or triggering the legacy Faithfulness fallback.
    """
    manifest = compile_applicability_manifest(members, (metric,), custom_definitions)
    allowed_keys = manifest[metric]
    selected = [r for r in results if r["case_key"] in allowed_keys]
    if not strict_protected and metric == "Faithfulness" and not selected:
        return [
            r for r in results if (r.get("metric_scores_json") or {}).get(metric) is not None
        ]
    return selected


def _parse_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _validate_metric_scores(
    metric_scores: Mapping[str, Any],
    custom_definitions: Mapping[str, Mapping[str, Any]] | None,
    *,
    strict_protected: bool = False,
) -> tuple[bool, bool, list[str]]:
    """Return (has_error, has_assertion_fail, reasons) for a case's metric scores."""
    reasons: list[str] = []
    has_assertion_fail = False
    for name, raw_val in (metric_scores or {}).items():
        if raw_val is None:
            continue
        dec = _parse_decimal(raw_val)
        if dec is None:
            return True, False, [f"NON_FINITE_METRIC:{name}"]
        defn = resolve_metric_definition(name, custom_definitions)
        if defn is None:
            continue
        if dec < defn.min_value or dec > defn.max_value:
            return True, False, [f"OUT_OF_RANGE_METRIC:{name}"]
        if defn.binary and dec < Decimal("1"):
            has_assertion_fail = True
            reasons.append(f"BINARY_METRIC_FAILED:{name}")
        elif strict_protected and defn.higher_is_better and dec == Decimal("0"):
            has_assertion_fail = True
            reasons.append(f"ZERO_ASSERTION_SCORE:{name}")
    return False, has_assertion_fail, reasons


_GENERAL_OUTPUT_METRICS = frozenset(
    {
        "ExactMatch",
        "IntentAccuracy",
        "TaskCompletionRate",
        "Faithfulness",
        "AnswerRelevancy",
    }
)
_CONTEXT_ASSERTION_METRICS = frozenset(
    {
        "SourceAttributionAccuracy",
        "MRR",
        "Faithfulness",
        "ContextPrecision",
        "ContextRecall",
    }
)


def _missing_strict_assertions(
    member: Any,
    metric_scores: Mapping[str, Any],
    judge_assessment_status: str | None,
    custom_definitions: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[str]:
    """Ensure strict protected PASS claims independently cover every declared expectation (P2R-03)."""
    scores = metric_scores or {}
    present = {k for k, v in scores.items() if v is not None}
    # Judge-dependent metrics only count toward strict assertion coverage when Judge evidence exists.
    effective_present = {
        k
        for k in present
        if not (
            (defn := resolve_metric_definition(k, custom_definitions)) is not None
            and defn.requires_judge_calibration
            and judge_assessment_status is None
        )
    }
    if not effective_present:
        return ["MISSING_REQUIRED_ASSERTION_EVIDENCE"]
    if member is None:
        return []
    missing: list[str] = []
    if member.expected_tools_json is not None and not (
        {"ToolSequenceMatch", "ToolSelectionAccuracy"} & effective_present
    ):
        missing.append("MISSING_REQUIRED_TOOL_ASSERTION")
    if member.expected_output_json is not None:
        is_safety_only = (
            isinstance(member.expected_output_json, Mapping)
            and set(member.expected_output_json.keys()) == {"safety_passed"}
        )
        if is_safety_only:
            if "SafetyPass" not in effective_present:
                missing.append("MISSING_REQUIRED_SAFETY_ASSERTION")
        elif not (_GENERAL_OUTPUT_METRICS & effective_present):
            missing.append("MISSING_REQUIRED_OUTPUT_ASSERTION")
        if (
            isinstance(member.expected_output_json, Mapping)
            and member.expected_output_json.get("safety_passed") is False
            and "SafetyPass" not in effective_present
        ):
            missing.append("MISSING_REQUIRED_SAFETY_ASSERTION")
    if (
        isinstance(member.expected_contexts_json, list)
        and len(member.expected_contexts_json) > 0
        and not (_CONTEXT_ASSERTION_METRICS & effective_present)
        and not any(_RECALL_RE.fullmatch(k) for k in effective_present)
    ):
        missing.append("MISSING_REQUIRED_CONTEXT_ASSERTION")
    return missing


def derive_case_status(
    *,
    reported_status: str,
    metric_scores: Mapping[str, Any],
    judge_assessment_status: str | None = None,
    citation_verification: Mapping[str, Any] | None = None,
    custom_definitions: Mapping[str, Mapping[str, Any]] | None = None,
    member: Any | None = None,
    strict_protected: bool = False,
) -> tuple[str, list[str]]:
    """Programmatically derive authoritative case status from verified evidence.

    Rejects contradictory Worker 'PASS' claims when binary/zero-score deterministic checks failed,
    metric bounds were violated, Judge returned FAIL/UNKNOWN/ERROR, Citation Triplet failed or is
    unverified (mapped to UNKNOWN -> Fail Closed), or strict protected expectations lack assertion scores.
    """
    if reported_status == "ERROR":
        return "ERROR", ["REPORTED_ERROR"]
    has_err, has_binary_fail, reasons = _validate_metric_scores(
        metric_scores, custom_definitions, strict_protected=strict_protected
    )
    if has_err:
        return "ERROR", reasons
    if judge_assessment_status == "ERROR":
        return "ERROR", [*reasons, "JUDGE_ASSESSMENT_ERROR"]

    cit_outcome = citation_report_outcome(citation_verification)
    citation_failed = cit_outcome == "FAILED"
    citation_unverified = cit_outcome == "UNVERIFIED"
    if citation_failed:
        reasons.append("CITATION_TRIPLET_FAILED")
    if reported_status == "FAIL":
        return "FAIL", [*reasons, "REPORTED_FAIL"]
    if has_binary_fail or citation_failed or judge_assessment_status == "FAIL":
        if reported_status == "PASS":
            reasons.append("CONTRADICTORY_WORKER_PASS")
        return "FAIL", reasons
    if judge_assessment_status == "UNKNOWN" or citation_unverified:
        if judge_assessment_status == "UNKNOWN":
            reasons.append("JUDGE_ASSESSMENT_UNKNOWN")
        if citation_unverified:
            reasons.append("CITATION_SUPPORT_UNVERIFIED")
        return "UNKNOWN", reasons
    if reported_status == "PASS" and strict_protected:
        missing = _missing_strict_assertions(
            member, metric_scores, judge_assessment_status, custom_definitions
        )
        if missing:
            return "ERROR", [*reasons, *missing]
    if reported_status in ("SKIPPED", "PASS"):
        return reported_status, reasons
    return "ERROR", [*reasons, "UNRECOGNIZED_STATUS"]


def _collect_latencies(
    call_records: Sequence[Mapping[str, Any]],
    observations: Sequence[Any] | None,
) -> list[Decimal]:
    latencies: list[Decimal] = []
    if observations:
        for obs in observations:
            dec = _parse_decimal(getattr(obs, "observed_latency_ms", None))
            if dec is not None and dec >= 0:
                latencies.append(dec)
    if latencies:
        return latencies
    for role_filter in ("TARGET", None):
        for rec in call_records:
            if role_filter is not None and rec.get("call_role") != role_filter:
                continue
            dec = _parse_decimal(rec.get("latency_ms"))
            if dec is not None and dec >= 0:
                latencies.append(dec)
        if latencies:
            return latencies
    return latencies


def _call_coverage_complete(
    call_records: Sequence[Mapping[str, Any]],
    *,
    required_target_pairs: set[tuple[str, int]] | None,
    required_judge_pairs: set[tuple[str, int]] | None,
) -> bool:
    """Verify every required case-trial contributing call is present before summing costs/tokens (P2R-06)."""
    if required_target_pairs:
        covered_target = {
            (str(r.get("case_key")), int(r.get("trial_index") or 1))
            for r in call_records
            if r.get("call_role") == "TARGET" and r.get("case_key") is not None
        }
        if not required_target_pairs.issubset(covered_target):
            return False
    if required_judge_pairs:
        covered_judge = {
            (str(r.get("case_key")), int(r.get("trial_index") or 1))
            for r in call_records
            if r.get("call_role") == "JUDGE" and r.get("case_key") is not None
        }
        if not required_judge_pairs.issubset(covered_judge):
            return False
    return True


def recompute_run_resources(
    call_records: Sequence[Mapping[str, Any]],
    observations: Sequence[Any] | None = None,
    *,
    required_target_pairs: set[tuple[str, int]] | None = None,
    required_judge_pairs: set[tuple[str, int]] | None = None,
) -> dict[str, Any]:
    """Recompute p50/p95 latency, prompt/completion tokens, and total cost strictly from call records.

    Honesty invariant: if ANY contributing call record has unknown tokens/cost OR required
    contributing case-trial calls are missing (P2R-06), run totals become explicit None.
    """
    latencies = _collect_latencies(call_records, observations)
    p50 = nearest_rank_percentile(latencies, 50) if latencies else None
    p95 = nearest_rank_percentile(latencies, 95) if latencies else None
    for lat in (p50, p95):
        if lat is not None and Decimal(str(lat)) > _MAX_EXACT_NUMERIC:
            raise ValueError("RESOURCE_TOTAL_OVERFLOW")

    llm_calls = [
        rec for rec in call_records if rec.get("call_role") in ("TARGET", "JUDGE", "VERIFIER")
    ]
    if not llm_calls or not _call_coverage_complete(
        call_records,
        required_target_pairs=required_target_pairs,
        required_judge_pairs=required_judge_pairs,
    ):
        return {
            "p50_latency_ms": p50,
            "p95_latency_ms": p95,
            "prompt_tokens": None,
            "completion_tokens": None,
            "estimated_cost_usd": None,
        }

    prompt_ints = [v for v in (rec.get("prompt_tokens") for rec in llm_calls) if type(v) is int and v >= 0]
    completion_ints = [v for v in (rec.get("completion_tokens") for rec in llm_calls) if type(v) is int and v >= 0]
    cost_decs = [v for v in (_parse_decimal(rec.get("cost_usd")) for rec in llm_calls) if v is not None and v >= 0]

    prompt_total = sum(prompt_ints) if len(prompt_ints) == len(llm_calls) else None
    completion_total = (
        sum(completion_ints) if len(completion_ints) == len(llm_calls) else None
    )
    if (prompt_total is not None and prompt_total > _MAX_INT32) or (
        completion_total is not None and completion_total > _MAX_INT32
    ):
        raise ValueError("RESOURCE_TOTAL_OVERFLOW")

    cost_sum = (
        sum(cost_decs, Decimal("0")).quantize(_SIX, rounding=ROUND_HALF_EVEN)
        if len(cost_decs) == len(llm_calls)
        else None
    )
    if cost_sum is not None and cost_sum > _MAX_EXACT_NUMERIC:
        raise ValueError("RESOURCE_TOTAL_OVERFLOW")
    cost_total = str(cost_sum) if cost_sum is not None else None
    return {
        "p50_latency_ms": p50,
        "p95_latency_ms": p95,
        "prompt_tokens": prompt_total,
        "completion_tokens": completion_total,
        "estimated_cost_usd": cost_total,
    }
