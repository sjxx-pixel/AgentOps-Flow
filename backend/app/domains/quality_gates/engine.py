from dataclasses import dataclass
from decimal import Decimal

from app.domains.evaluations.metric_registry import (
    RESOURCE_METRICS as RESOURCE_METRICS,
    policy_has_deterministic_hard_gate,
)


@dataclass(frozen=True)
class Evidence:
    project_id: str
    content_hash: str
    config_hash: str
    case_count: int
    metrics: dict
    status: str
    failure_reason: str | None
    total_trials: int = 1
    aggregation_policy: str | None = None
    engine_versions: dict[str, str] | None = None
    unknown_required_case_count: int = 0


def comparability(target, base):
    if base is None:
        return "NO_BASELINE"
    if target is None or target.project_id != base.project_id or target.content_hash != base.content_hash:
        return "INCOMPATIBLE"
    if (target.config_hash != base.config_hash
            or target.total_trials != base.total_trials
            or target.aggregation_policy != base.aggregation_policy
            or (target.engine_versions or {}) != (base.engine_versions or {})):
        return "LIMITED"
    return "DIRECT"


@dataclass(frozen=True)
class Outcome:
    verdict: str
    comparability: str
    results: list
    classification: str | None
    delivery: str


def _evaluate_rule(rule, tests, target, base, comparison, baseline_ineligible_reason):
    source, name = rule["source"], rule["metric"]
    source_metrics = tests if source == "TEST" else target.metrics if target else None
    value = source_metrics.get(name) if source_metrics is not None else None
    problem = None
    measured = None
    if source_metrics is None:
        problem = "MISSING_REPORT"
    elif source == "BASELINE_DELTA" and comparison != "DIRECT":
        problem = "INCOMPATIBLE_BASELINE"
    elif value is None or (
        source == "BASELINE_DELTA"
        and (base.metrics.get(name) is None or base.status != "COMPLETED")
    ):
        problem = "UNCOMPUTABLE_METRIC"
    else:
        measured = Decimal(str(value))
        if source == "BASELINE_DELTA":
            base_dec = Decimal(str(base.metrics[name]))
            measured -= base_dec
            if rule.get("delta_mode", "ABSOLUTE") == "RELATIVE":
                if base_dec == 0:
                    problem = "UNCOMPUTABLE_METRIC"
                else:
                    measured = (measured / abs(base_dec)).quantize(Decimal("0.000001"))

    if problem:
        verdict = "ERROR"
        observed = None
        reason = (
            f"BASELINE_INELIGIBLE: {baseline_ineligible_reason}"
            if problem == "INCOMPATIBLE_BASELINE" and baseline_ineligible_reason
            else problem
        )
    else:
        observed = str(measured)
        threshold = Decimal(str(rule["threshold"]))
        cmp_op = rule.get("comparison")
        if cmp_op in ("GE", "GTE"):
            passed = measured >= threshold
        elif cmp_op == "GT":
            passed = measured > threshold
        elif cmp_op in ("LE", "LTE"):
            passed = measured <= threshold
        elif cmp_op == "LT":
            passed = measured < threshold
        else:
            return "UNCOMPUTABLE_METRIC", dict(
                id=rule["id"],
                observed=None,
                threshold=rule["threshold"],
                outcome="ERROR",
                reason="UNCOMPUTABLE_METRIC",
            )
        verdict = (
            "PASS" if passed else ("FAIL" if rule["severity"] == "BLOCK" else "WARNING")
        )
        reason = "Threshold met" if verdict == "PASS" else "Threshold missed"
    return problem, dict(
        id=rule["id"],
        observed=observed,
        threshold=rule["threshold"],
        outcome=verdict,
        reason=reason,
    )


def _evaluate_rules(
    rules, tests, target, base, comparison, baseline_ineligible_reason, *, allow_eval_skip: bool
):
    error = None
    outcomes = []
    for rule in rules:
        if allow_eval_skip and rule["source"] in ("EVAL", "BASELINE_DELTA"):
            outcomes.append(
                dict(
                    id=rule["id"],
                    observed=None,
                    threshold=rule["threshold"],
                    outcome="SKIPPED",
                    reason="EVAL_SKIPPED",
                )
            )
            continue
        problem, item = _evaluate_rule(
            rule, tests, target, base, comparison, baseline_ineligible_reason
        )
        error = error or problem
        outcomes.append(item)
    return error, outcomes


class GateEngine:
    @staticmethod
    def evaluate(
        policy,
        tests=None,
        target=None,
        base=None,
        *,
        evaluator_failed=False,
        missing_report=False,
        baseline_ineligible_reason: str | None = None,
        eval_disabled: bool = False,
        require_deterministic_hard_gate: bool = False,
        unknown_required_approved: bool = False,
    ):
        allow_eval_skip = bool(
            eval_disabled and getattr(policy, "allow_skipped_eval", False) and target is None
        )
        comparison = (
            "NO_BASELINE"
            if (not policy.enabled or allow_eval_skip)
            else (
                "INCOMPATIBLE"
                if base is None and baseline_ineligible_reason
                else comparability(target, base)
            )
        )
        if evaluator_failed:
            return Outcome("ERROR", comparison, [], "EVALUATOR_FAILURE", "GATE_BLOCKED")
        if missing_report:
            return Outcome("ERROR", comparison, [], "MISSING_REPORT", "GATE_BLOCKED")
        if target is not None and target.case_count == 0:
            return Outcome("ERROR", comparison, [], "EMPTY_DATASET", "GATE_BLOCKED")
        if target is not None and target.status == "ERROR":
            reason = target.failure_reason or ""
            classification = next(
                (
                    k
                    for k in (
                        "MODEL_UNAVAILABLE",
                        "EGRESS_DENIED",
                        "MISSING_ENGINE_REPORT",
                        "ENGINE_SCHEMA_MISMATCH",
                        "ENGINE_VERSION_MISMATCH",
                        "METRIC_OWNERSHIP_CONFLICT",
                        "MISSING_REPORT",
                    )
                    if k in reason
                ),
                "EVALUATOR_FAILURE",
            )
            return Outcome("ERROR", comparison, [], classification, "GATE_BLOCKED")
        if not policy.enabled:
            return Outcome("SKIPPED", "NO_BASELINE", [], None, "SUCCEEDED")
        if not policy.rules_json:
            return Outcome("ERROR", comparison, [], "EMPTY_POLICY", "GATE_BLOCKED")
        if require_deterministic_hard_gate and not policy_has_deterministic_hard_gate(
            policy.rules_json
        ):
            return Outcome(
                "ERROR",
                comparison,
                [],
                "HIGH_RISK_DETERMINISTIC_GATE_REQUIRED",
                "GATE_BLOCKED",
            )
        error, outcomes = _evaluate_rules(
            policy.rules_json,
            tests,
            target,
            base,
            comparison,
            baseline_ineligible_reason,
            allow_eval_skip=allow_eval_skip,
        )
        verdicts = {item["outcome"] for item in outcomes}
        final = (
            "ERROR"
            if error
            else next((v for v in ("FAIL", "WARNING", "SKIPPED") if v in verdicts), "PASS")
        )
        if (
            not allow_eval_skip
            and target is not None
            and target.unknown_required_case_count > 0
            and not unknown_required_approved
            and not error
        ):
            return Outcome(
                "ERROR",
                comparison,
                outcomes,
                "UNKNOWN_REQUIRED_OUTCOME",
                "GATE_BLOCKED",
            )
        blocked = final in ("ERROR", "FAIL") or (final == "WARNING" and policy.block_warning)
        return Outcome(final, comparison, outcomes, error, "GATE_BLOCKED" if blocked else "SUCCEEDED")
