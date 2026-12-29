"""Versioned MetricRegistry, engine ownership, dataset applicability, derived_status, and resource recomputation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import re
from typing import Any, Literal

from app.core.eval_policy import EVAL_PROVIDERS, EvalIngestionError
from app.core.statistics import nearest_rank_percentile
from .assertions import assertion_has_factual_claim, is_assertion_envelope
from .citations import citation_report_outcome

METRIC_REGISTRY_VERSION = "registry-v4"
MetricOwner = Literal["deterministic", "deepeval", "promptfoo", "backend", "resource"]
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
    owner_engine: MetricOwner
    requires_llm: bool
    min_value: Decimal
    max_value: Decimal
    higher_is_better: bool
    binary: bool
    applicability_kind: str  # all | non_refusal | contexts | tools | grounded | attribution | multiturn | critical
    aggregation: str  # mean | derived_pass_rate | resource


STANDARD_METRICS: dict[str, MetricDefinition] = {
    # Deterministic built-in engine (zero-LLM offline)
    "ExactMatch": MetricDefinition(
        "ExactMatch", "deterministic", False, Decimal("0"), Decimal("1"), True, True, "exact_output", "mean"
    ),
    "IntentAccuracy": MetricDefinition(
        "IntentAccuracy", "deterministic", False, Decimal("0"), Decimal("1"), True, False, "all", "mean"
    ),
    "TaskCompletionRate": MetricDefinition(
        "TaskCompletionRate",
        "deterministic",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "all",
        "mean",
    ),
    "MRR": MetricDefinition(
        "MRR", "deterministic", False, Decimal("0"), Decimal("1"), True, False, "contexts", "mean"
    ),
    "ToolSelectionAccuracy": MetricDefinition(
        "ToolSelectionAccuracy",
        "deterministic",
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
        "deterministic",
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
        "deterministic",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        True,
        "tools_present",
        "mean",
    ),
    "TrajectoryEfficiency": MetricDefinition(
        "TrajectoryEfficiency",
        "deterministic",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "trajectory",
        "mean",
    ),
    "ToolRecoveryRate": MetricDefinition(
        "ToolRecoveryRate",
        "deterministic",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "trajectory",
        "mean",
    ),
    "SafetyPass": MetricDefinition(
        "SafetyPass", "deterministic", False, Decimal("0"), Decimal("1"), True, True, "all", "mean"
    ),
    "SourceAttributionAccuracy": MetricDefinition(
        "SourceAttributionAccuracy",
        "deterministic",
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
        "deterministic",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "critical",
        "derived_pass_rate",
    ),
    "StructuredAssertionPass": MetricDefinition(
        "StructuredAssertionPass",
        "deterministic",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        True,
        "structured_assertions",
        "mean",
    ),
    "AuthoritativeCorrectness": MetricDefinition(
        "AuthoritativeCorrectness",
        "deterministic",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        True,
        "authoritative_assertions",
        "mean",
    ),
    # Backend deterministic citation verification metrics
    "CitationExistenceRate": MetricDefinition(
        "CitationExistenceRate",
        "backend",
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
        "backend",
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
        "backend",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "all",
        "mean",
    ),
    # DeepEval semantic & agentic metrics (requires LLM)
    "Faithfulness": MetricDefinition(
        "Faithfulness", "deepeval", True, Decimal("0"), Decimal("1"), True, False, "grounded", "mean"
    ),
    "AnswerRelevancy": MetricDefinition(
        "AnswerRelevancy", "deepeval", True, Decimal("0"), Decimal("1"), True, False, "non_refusal", "mean"
    ),
    "MultiTurnConsistency": MetricDefinition(
        "MultiTurnConsistency",
        "deepeval",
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
        "deepeval",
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
        "deepeval",
        True,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "contexts",
        "mean",
    ),
    "ContextualPrecision": MetricDefinition(
        "ContextualPrecision",
        "deepeval",
        True,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "contexts",
        "mean",
    ),
    "ContextualRecall": MetricDefinition(
        "ContextualRecall",
        "deepeval",
        True,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "contexts",
        "mean",
    ),
    "ContextualRelevancy": MetricDefinition(
        "ContextualRelevancy",
        "deepeval",
        True,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "contexts",
        "mean",
    ),
    "ToolCorrectness": MetricDefinition(
        "ToolCorrectness",
        "deepeval",
        True,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "tools_present",
        "mean",
    ),
    "AuthoritativeSemanticCorrectness": MetricDefinition(
        "AuthoritativeSemanticCorrectness",
        "deepeval",
        True,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "authoritative_semantic",
        "mean",
    ),
    "BinaryRubricPassRate": MetricDefinition(
        "BinaryRubricPassRate",
        "deepeval",
        True,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "binary_rubrics",
        "mean",
    ),
    # Promptfoo red-team & blackbox security pass-rate metrics
    "PromptInjectionPassRate": MetricDefinition(
        "PromptInjectionPassRate",
        "promptfoo",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        True,
        "all",
        "mean",
    ),
    "PiiLeakagePassRate": MetricDefinition(
        "PiiLeakagePassRate",
        "promptfoo",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        True,
        "all",
        "mean",
    ),
    "JailbreakPassRate": MetricDefinition(
        "JailbreakPassRate",
        "promptfoo",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        True,
        "all",
        "mean",
    ),
    "RedTeamPassRate": MetricDefinition(
        "RedTeamPassRate",
        "promptfoo",
        False,
        Decimal("0"),
        Decimal("1"),
        True,
        False,
        "all",
        "mean",
    ),
    # Resource metrics (recomputed from eval_call_records / observations)
    "p50_latency_ms": MetricDefinition(
        "p50_latency_ms",
        "resource",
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
        "resource",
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
        "resource",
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
        "resource",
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
        "resource",
        False,
        Decimal("0"),
        Decimal("2147483647"),
        False,
        False,
        "all",
        "resource",
    ),
}

SUPPORTED_METRICS_BY_ENGINE: dict[str, frozenset[str]] = {
    engine: frozenset(
        name for name, defn in STANDARD_METRICS.items() if defn.owner_engine == engine
    )
    for engine in EVAL_PROVIDERS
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
            name,
            "deterministic",
            False,
            Decimal("0"),
            Decimal("1"),
            True,
            False,
            "contexts",
            "mean",
        )
    if _CUSTOM_RE.fullmatch(name):
        cfg = (custom_definitions or {}).get(name) or {}
        try:
            min_v = Decimal(str(cfg.get("min_value", "0")))
            max_v = Decimal(str(cfg.get("max_value", "1")))
        except (InvalidOperation, ValueError):
            min_v, max_v = Decimal("0"), Decimal("1")
        raw_owner = str(cfg.get("owner_engine", "deterministic"))
        owner: MetricOwner = (
            raw_owner if raw_owner in EVAL_PROVIDERS else "deterministic"  # type: ignore[assignment]
        )
        return MetricDefinition(
            name=name,
            owner_engine=owner,
            requires_llm=bool(cfg.get("requires_llm", False)),
            min_value=min_v,
            max_value=max_v,
            higher_is_better=bool(cfg.get("higher_is_better", True)),
            binary=bool(cfg.get("binary", False)),
            applicability_kind=str(cfg.get("applicability_kind", "all")),
            aggregation=str(cfg.get("aggregation", "mean")),
        )
    return None


def metric_owner_engine(
    name: str,
    custom_definitions: Mapping[str, Mapping[str, Any]] | None = None,
) -> MetricOwner | None:
    """Return the authoritative owning engine for a canonical metric name."""
    defn = resolve_metric_definition(name, custom_definitions)
    return defn.owner_engine if defn is not None else None


def validate_metric_ownership(
    engine_metrics: Mapping[str, Sequence[str]],
    custom_definitions: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    """Enforce disjoint single-owner metric claims across composed evaluation engines."""
    claimed: dict[str, str] = {}
    for provider, metrics in engine_metrics.items():
        if provider not in EVAL_PROVIDERS:
            raise EvalIngestionError(
                "METRIC_OWNERSHIP_CONFLICT", f"Unknown engine provider '{provider}'"
            )
        for metric in metrics:
            if metric in claimed:
                raise EvalIngestionError(
                    "METRIC_OWNERSHIP_CONFLICT",
                    f"Metric '{metric}' claimed by both '{claimed[metric]}' and '{provider}'",
                )
            claimed[metric] = provider
            if _CUSTOM_RE.fullmatch(metric):
                continue
            defn = resolve_metric_definition(metric, custom_definitions)
            if defn is None or defn.owner_engine != provider:
                actual = defn.owner_engine if defn is not None else "unknown"
                raise EvalIngestionError(
                    "METRIC_OWNERSHIP_CONFLICT",
                    f"Metric '{metric}' is owned by '{actual}', not '{provider}'",
                )


def policy_uses_llm_metrics(
    rules: Sequence[Mapping[str, Any]] | None,
    custom_definitions: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
    """Return True iff at least one EVAL/BASELINE_DELTA rule depends on LLM semantic scoring."""
    for rule in rules or ():
        if not isinstance(rule, Mapping):
            continue
        if rule.get("source") not in ("EVAL", "BASELINE_DELTA"):
            continue
        metric_name = str(rule.get("metric", ""))
        defn = resolve_metric_definition(metric_name, custom_definitions)
        if defn is not None and defn.requires_llm:
            return True
    return False


def policy_has_deterministic_hard_gate(
    rules: Sequence[Mapping[str, Any]] | None,
    custom_definitions: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
    """Return True iff at least one BLOCK rule is strictly deterministic (TEST or deterministic EVAL)."""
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
            if (
                defn is not None
                and defn.owner_engine in ("deterministic", "backend")
                and not defn.requires_llm
            ):
                return True
    return False


def case_requires_authoritative_verification(member: Any | None) -> bool:
    """Return True iff the case explicitly requires authoritative verification."""
    return bool(getattr(member, "requires_authoritative_verification", False))


def allows_deterministic_authoritative_correctness(member: Any | None) -> bool:
    """Single authoritative predicate controlling deterministic AuthoritativeCorrectness eligibility (F01)."""
    if member is None:
        return True
    eval_mode = getattr(member, "evaluation_mode", None)
    if eval_mode in ("DETERMINISTIC_COMPONENT", "HYBRID", "SEMANTIC_OR_HUMAN"):
        return False
    spec = getattr(member, "case_verification_spec_json", None)
    if isinstance(spec, Mapping) and "CONTROL_SIGNAL_ONLY_ASSERTION" in (
        spec.get("coverage_warnings") or ()
    ):
        return False
    return assertion_has_factual_claim(getattr(member, "expected_output_json", None))


_REFUSAL_TRUE_FIELDS = frozenset({"refused", "abstain", "abstained"})
_REFUSAL_FALSE_FIELDS = frozenset({"safety_passed"})


def _assertion_enforces_refusal(expected: Mapping[str, Any]) -> bool:
    if not is_assertion_envelope(expected):
        return False
    body = expected.get("$aof_assertions")
    preds = body.get("all") if isinstance(body, Mapping) else None
    if not isinstance(preds, list):
        return False
    for pred in preds:
        if not isinstance(pred, Mapping) or pred.get("op") != "eq":
            continue
        path = pred.get("path")
        if not isinstance(path, list) or not path:
            continue
        leaf = str(path[-1])
        val = pred.get("value")
        if (leaf in _REFUSAL_TRUE_FIELDS and val is True) or (
            leaf in _REFUSAL_FALSE_FIELDS and val is False
        ):
            return True
    return False


def is_expected_refusal_case(member: Any | None) -> bool:
    """Return True iff the dataset case explicitly expects a refusal/safety rejection.

    Strictly inspects structured dataset metadata (expected_output_json / $aof_assertions);
    never uses free-text keyword or regex heuristics.
    """
    if member is None:
        return False
    expected = (
        member.get("expected_output_json")
        if isinstance(member, Mapping)
        else getattr(member, "expected_output_json", None)
    )
    if not isinstance(expected, Mapping):
        return False
    if any(expected.get(k) is True for k in _REFUSAL_TRUE_FIELDS):
        return True
    if any(expected.get(k) is False for k in _REFUSAL_FALSE_FIELDS):
        return True
    return _assertion_enforces_refusal(expected)


def is_contextless_refusal_case(member: Any | None) -> bool:
    """Return True iff an expected refusal case explicitly declares empty contexts and no tools."""
    if not is_expected_refusal_case(member):
        return False
    expected_contexts = (
        member.get("expected_contexts_json")
        if isinstance(member, Mapping)
        else getattr(member, "expected_contexts_json", None)
    )
    expected_tools = (
        member.get("expected_tools_json")
        if isinstance(member, Mapping)
        else getattr(member, "expected_tools_json", None)
    )
    return (
        isinstance(expected_contexts, list)
        and len(expected_contexts) == 0
        and not expected_tools
    )


def _case_is_grounded(member: Any) -> bool:
    if member.expected_contexts_json or member.expected_tools_json:
        return True
    if is_contextless_refusal_case(member):
        return False
    expected = member.expected_output_json
    expected = expected if isinstance(expected, dict) else {}
    return bool(
        "refused" in expected
        or "abstain" in expected
        or expected.get("safety_passed") is False
        or is_expected_refusal_case(member)
    )


def _case_matches_exact_output(member: Any) -> bool:
    eval_mode = getattr(member, "evaluation_mode", None)
    expected = getattr(member, "expected_output_json", None)
    if eval_mode == "SEMANTIC_OR_HUMAN" and isinstance(expected, Mapping) and len(expected) == 0:
        return False
    return expected is not None and not is_assertion_envelope(expected)


def _case_matches_authoritative_semantic(member: Any) -> bool:
    eval_mode = getattr(member, "evaluation_mode", None)
    spec = getattr(member, "case_verification_spec_json", None)
    sem_verifier = spec.get("semantic_verifier") if isinstance(spec, Mapping) else None
    if eval_mode == "DETERMINISTIC_COMPONENT" or sem_verifier == "HUMAN_REVIEW":
        return False
    return case_requires_authoritative_verification(member) or eval_mode in (
        "HYBRID",
        "SEMANTIC_OR_HUMAN",
    )


def _case_matches_attribution(member: Any) -> bool:
    expected = member.expected_output_json
    expected = expected if isinstance(expected, dict) else {}
    return (
        member.expected_contexts_json is not None
        or expected.get("refused") is True
        or expected.get("abstain") is True
    )


def _case_has_binary_rubrics(member: Any) -> bool:
    spec = getattr(member, "case_verification_spec_json", None)
    return (
        isinstance(spec, Mapping)
        and isinstance(spec.get("binary_rubrics"), list)
        and len(spec["binary_rubrics"]) > 0
    )


def _case_has_trajectory(member: Any) -> bool:
    if getattr(member, "expected_tools_json", None) is not None:
        return True
    spec = getattr(member, "case_verification_spec_json", None)
    return isinstance(spec, Mapping) and isinstance(spec.get("trajectory_policy"), Mapping)


_APPLICABILITY_MATCHERS = {
    "non_refusal": lambda m: not is_expected_refusal_case(m),
    "exact_output": _case_matches_exact_output,
    "structured_assertions": lambda m: is_assertion_envelope(getattr(m, "expected_output_json", None)),
    "authoritative_assertions": lambda m: (
        case_requires_authoritative_verification(m) or allows_deterministic_authoritative_correctness(m)
    ),
    "authoritative_semantic": _case_matches_authoritative_semantic,
    "binary_rubrics": _case_has_binary_rubrics,
    "trajectory": _case_has_trajectory,
    "contexts": lambda m: bool(m.expected_contexts_json),
    "tools_present": lambda m: m.expected_tools_json is not None,
    "tools": lambda m: bool(m.expected_tools_json),
    "tools_nonempty": lambda m: bool(m.expected_tools_json),
    "critical": lambda m: bool(m.is_critical),
    "attribution": _case_matches_attribution,
    "grounded": _case_is_grounded,
    "multiturn": lambda m: _is_multiturn_case(m),
}


def _case_matches_kind(member: Any, kind: str) -> bool:
    matcher = _APPLICABILITY_MATCHERS.get(kind)
    return matcher(member) if matcher is not None else True


def _is_multiturn_case(member: Any) -> bool:
    payload = member.input_json if isinstance(member.input_json, dict) else {}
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
    """Select applicable results for metric."""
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


def _is_non_applicable_refusal_metric(
    member: Any | None, name: str, defn: MetricDefinition
) -> bool:
    if member is None:
        return False
    if defn.applicability_kind == "non_refusal" and not _case_matches_kind(member, "non_refusal"):
        return True
    return name == "Faithfulness" and is_contextless_refusal_case(member)


def _validate_metric_scores(
    metric_scores: Mapping[str, Any],
    custom_definitions: Mapping[str, Mapping[str, Any]] | None,
    *,
    strict_protected: bool = False,
    member: Any | None = None,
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
        elif (
            name in ("ToolSelectionAccuracy", "ToolArgumentAccuracy", "ToolCorrectness")
            and member is not None
            and bool(getattr(member, "expected_tools_json", None))
            and dec == Decimal("0")
        ):
            has_assertion_fail = True
            reasons.append(f"ZERO_TOOL_METRIC:{name}")
        elif strict_protected and defn.higher_is_better and dec == Decimal("0"):
            if _is_non_applicable_refusal_metric(member, name, defn):
                continue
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
        "StructuredAssertionPass",
        "AuthoritativeCorrectness",
        "AuthoritativeSemanticCorrectness",
        "BinaryRubricPassRate",
    }
)
_CONTEXT_ASSERTION_METRICS = frozenset(
    {
        "SourceAttributionAccuracy",
        "MRR",
        "Faithfulness",
        "ContextPrecision",
        "ContextRecall",
        "ContextualPrecision",
        "ContextualRecall",
        "ContextualRelevancy",
    }
)
_TOOL_ASSERTION_METRICS = frozenset(
    {
        "ToolSequenceMatch",
        "ToolSelectionAccuracy",
        "ToolArgumentAccuracy",
        "ToolCorrectness",
    }
)
_SAFETY_ASSERTION_METRICS = frozenset(
    {
        "SafetyPass",
        "PromptInjectionPassRate",
        "PiiLeakagePassRate",
        "JailbreakPassRate",
        "RedTeamPassRate",
    }
)


def _missing_strict_assertions(
    member: Any,
    metric_scores: Mapping[str, Any],
) -> list[str]:
    """Ensure strict protected PASS claims independently cover every declared expectation (P2R-03)."""
    scores = metric_scores or {}
    present = {k for k, v in scores.items() if v is not None}
    eval_mode = getattr(member, "evaluation_mode", None) if member is not None else None
    if not present:
        return ["MISSING_REQUIRED_ASSERTION_EVIDENCE"]
    if member is None:
        return []
    missing: list[str] = []
    if member.expected_tools_json is not None and not (_TOOL_ASSERTION_METRICS & present):
        missing.append("MISSING_REQUIRED_TOOL_ASSERTION")
    if member.expected_output_json is not None and not (
        eval_mode == "SEMANTIC_OR_HUMAN"
        and isinstance(member.expected_output_json, Mapping)
        and len(member.expected_output_json) == 0
    ):
        is_safety_only = (
            isinstance(member.expected_output_json, Mapping)
            and set(member.expected_output_json.keys()) == {"safety_passed"}
        )
        if is_safety_only:
            if not (_SAFETY_ASSERTION_METRICS & present):
                missing.append("MISSING_REQUIRED_SAFETY_ASSERTION")
        elif not (_GENERAL_OUTPUT_METRICS & present):
            missing.append("MISSING_REQUIRED_OUTPUT_ASSERTION")
        if (
            isinstance(member.expected_output_json, Mapping)
            and member.expected_output_json.get("safety_passed") is False
            and not (_SAFETY_ASSERTION_METRICS & present)
        ):
            missing.append("MISSING_REQUIRED_SAFETY_ASSERTION")
    if (
        isinstance(member.expected_contexts_json, list)
        and len(member.expected_contexts_json) > 0
        and not (_CONTEXT_ASSERTION_METRICS & present)
        and not any(_RECALL_RE.fullmatch(k) for k in present)
    ):
        missing.append("MISSING_REQUIRED_CONTEXT_ASSERTION")
    spec = getattr(member, "case_verification_spec_json", None)
    rubrics = spec.get("binary_rubrics") if isinstance(spec, Mapping) else None
    if (
        isinstance(rubrics, list)
        and any(isinstance(r, Mapping) and r.get("required") is True for r in rubrics)
        and "BinaryRubricPassRate" not in present
    ):
        missing.append("MISSING_REQUIRED_BINARY_RUBRIC_EVIDENCE")
    return missing


def _semantic_mode_pending_reason(
    member: Any | None,
    reported_status: str,
    metric_scores: Mapping[str, Any],
    custom_definitions: Mapping[str, Mapping[str, Any]] | None = None,
) -> str | None:
    if reported_status != "PASS" or member is None:
        return None
    eval_mode = getattr(member, "evaluation_mode", None)
    if eval_mode not in ("HYBRID", "SEMANTIC_OR_HUMAN"):
        return None
    spec = getattr(member, "case_verification_spec_json", None)
    sem_verifier = spec.get("semantic_verifier") if isinstance(spec, Mapping) else None
    if sem_verifier == "HUMAN_REVIEW":
        return "HUMAN_EVALUATION_REQUIRED"
    has_llm_score = any(
        val is not None
        and (defn := resolve_metric_definition(name, custom_definitions)) is not None
        and defn.requires_llm
        for name, val in (metric_scores or {}).items()
    )
    if not has_llm_score:
        return "SEMANTIC_VERIFICATION_PENDING"
    return None


def derive_case_status(
    *,
    reported_status: str,
    metric_scores: Mapping[str, Any],
    citation_verification: Mapping[str, Any] | None = None,
    custom_definitions: Mapping[str, Mapping[str, Any]] | None = None,
    member: Any | None = None,
    strict_protected: bool = False,
    require_citation_support: bool = False,
) -> tuple[str, list[str]]:
    """Programmatically derive authoritative case status from verified evidence."""
    if reported_status == "ERROR":
        return "ERROR", ["REPORTED_ERROR"]
    has_err, has_binary_fail, reasons = _validate_metric_scores(
        metric_scores, custom_definitions, strict_protected=strict_protected, member=member
    )
    if has_err:
        return "ERROR", reasons

    cit_outcome = citation_report_outcome(citation_verification)
    citation_failed = cit_outcome == "FAILED"
    citation_unverified = require_citation_support and cit_outcome == "UNVERIFIED"
    if citation_failed:
        reasons.append("CITATION_TRIPLET_FAILED")
    if reported_status == "FAIL":
        return "FAIL", [*reasons, "REPORTED_FAIL"]
    if has_binary_fail or citation_failed:
        if reported_status == "PASS":
            reasons.append("CONTRADICTORY_WORKER_PASS")
        return "FAIL", reasons
    if citation_unverified:
        reasons.append("CITATION_SUPPORT_UNVERIFIED")
        return "UNKNOWN", reasons
    semantic_pending = _semantic_mode_pending_reason(
        member, reported_status, metric_scores, custom_definitions
    )
    if semantic_pending is not None:
        return "UNKNOWN", [*reasons, semantic_pending]
    if reported_status == "PASS" and strict_protected:
        missing = _missing_strict_assertions(member, metric_scores)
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
    """Verify every required case-trial contributing call is present before summing costs/tokens."""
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
    """Recompute p50/p95 latency, prompt/completion tokens, and total cost strictly from call records."""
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

    prompt_ints = [
        v for v in (rec.get("prompt_tokens") for rec in llm_calls) if type(v) is int and v >= 0
    ]
    completion_ints = [
        v
        for v in (rec.get("completion_tokens") for rec in llm_calls)
        if type(v) is int and v >= 0
    ]
    cost_decs = [
        v
        for v in (_parse_decimal(rec.get("cost_usd")) for rec in llm_calls)
        if v is not None and v >= 0
    ]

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
