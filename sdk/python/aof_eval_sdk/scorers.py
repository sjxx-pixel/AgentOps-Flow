"""Built-in zero-LLM deterministic scorers and `@scorer` custom decorator for AgentOpsFlow."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
import inspect
import math
import re
from typing import Any

from .models import EvalCase, Score, six_decimal, strict_json_equal, to_finite_decimal

ASSERTION_KEY = "$aof_assertions"
ALLOWED_OPS = frozenset({"eq", "exists", "absent", "type", "in", "range", "length", "set_eq"})
ALLOWED_JSON_TYPES = frozenset(
    {"null", "boolean", "integer", "number", "string", "array", "object"}
)
_CUSTOM_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_MISSING = object()


def _is_scalar(value: Any) -> bool:
    if value is None or isinstance(value, (bool, str, int)):
        return True
    return isinstance(value, float) and math.isfinite(value)


def _scalar_key(value: Any) -> tuple[str, Any]:
    if value is None:
        return ("null", None)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, float)):
        return ("num", Decimal(str(value)))
    return ("str", value)


def _resolve_path(document: Any, path: list[Any]) -> Any:
    current = document
    for seg in path:
        if isinstance(seg, str):
            if not isinstance(current, Mapping) or seg not in current:
                return _MISSING
            current = current[seg]
        elif type(seg) is int and seg >= 0:
            if not isinstance(current, list) or seg >= len(current):
                return _MISSING
            current = current[seg]
        else:
            raise ValueError("INVALID_ASSERTION_PATH_SEGMENT")
    return current


def _json_type_matches(value: Any, expected_type: str) -> bool:
    if expected_type == "null":
        return value is None
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return type(value) is int
    if expected_type == "number":
        return (type(value) is int) or (isinstance(value, float) and math.isfinite(value))
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, Mapping)
    return False


def _eval_range_predicate(val: Any, pred: Mapping[str, Any]) -> tuple[bool, str]:
    dec = to_finite_decimal(val)
    if dec is None:
        return (False, "NON_NUMERIC_VALUE")
    if "min" in pred and dec < Decimal(str(pred["min"])):
        return (False, "BELOW_MIN")
    if "max" in pred and dec > Decimal(str(pred["max"])):
        return (False, "ABOVE_MAX")
    return (True, "OK")


def _eval_length_predicate(val: Any, pred: Mapping[str, Any]) -> tuple[bool, str]:
    if not isinstance(val, (str, list)):
        return (False, "NON_SIZED_VALUE")
    if "min" in pred and len(val) < int(pred["min"]):
        return (False, "LENGTH_BELOW_MIN")
    if "max" in pred and len(val) > int(pred["max"]):
        return (False, "LENGTH_ABOVE_MAX")
    return (True, "OK")


def _eval_set_eq_predicate(val: Any, pred: Mapping[str, Any]) -> tuple[bool, str]:
    vals = pred.get("values")
    if not isinstance(vals, list) or not vals or not all(_is_scalar(i) for i in vals):
        raise ValueError("INVALID_ASSERTION_VALUES:set_eq")
    if not isinstance(val, list) or not all(_is_scalar(i) for i in val):
        return (False, "NOT_SCALAR_ARRAY")
    return ({_scalar_key(i) for i in val} == {_scalar_key(i) for i in vals}, "SET_MISMATCH")


def _eval_single_predicate(actual: Any, pred: Mapping[str, Any]) -> tuple[bool, str]:
    op = pred.get("op")
    if not isinstance(op, str) or op not in ALLOWED_OPS:
        raise ValueError(f"UNSUPPORTED_ASSERTION_OP:{op}")
    raw_path = pred.get("path")
    if not isinstance(raw_path, list) or len(raw_path) > 8:
        raise ValueError("INVALID_ASSERTION_PATH")
    val = _resolve_path(actual, raw_path)
    if op == "exists":
        return (val is not _MISSING, "MISSING_PATH")
    if op == "absent":
        return (val is _MISSING, "UNEXPECTED_PATH_PRESENT")
    if val is _MISSING:
        return (False, "MISSING_PATH")
    if op == "eq":
        return (strict_json_equal(val, pred.get("value")), "VALUE_MISMATCH")
    if op == "type":
        t_name = str(pred.get("type") or "")
        if t_name not in ALLOWED_JSON_TYPES:
            raise ValueError("INVALID_ASSERTION_TYPE")
        return (_json_type_matches(val, t_name), "TYPE_MISMATCH")
    if op == "in":
        vals = pred.get("values")
        if not isinstance(vals, list) or not vals:
            raise ValueError("INVALID_ASSERTION_VALUES:in")
        return (any(strict_json_equal(val, opt) for opt in vals), "NOT_IN_ALLOWED_VALUES")
    if op == "range":
        return _eval_range_predicate(val, pred)
    if op == "length":
        return _eval_length_predicate(val, pred)
    return _eval_set_eq_predicate(val, pred)


def evaluate_aof_assertions(actual: Any, envelope: Mapping[str, Any]) -> tuple[bool, list[str]]:
    if set(envelope.keys()) != {ASSERTION_KEY}:
        raise ValueError("INVALID_ASSERTION_ENVELOPE_KEYS")
    body = envelope.get(ASSERTION_KEY)
    if not isinstance(body, Mapping) or body.get("version") != 1:
        raise ValueError("INVALID_ASSERTION_BODY")
    preds = body.get("all")
    if not isinstance(preds, list) or not 1 <= len(preds) <= 32:
        raise ValueError("INVALID_ASSERTION_PREDICATE_COUNT")
    failures: list[str] = []
    for idx, pred in enumerate(preds):
        if not isinstance(pred, Mapping):
            raise ValueError("INVALID_ASSERTION_PREDICATE")
        ok, reason = _eval_single_predicate(actual, pred)
        if not ok:
            failures.append(f"[{idx}]{pred.get('op')}:{reason}")
    return (len(failures) == 0, failures)


@dataclass
class ScorerOutcome:
    status: str  # PASS | FAIL | ERROR | SKIPPED
    metrics: dict[str, str | None]
    failure_reason: str | None = None
    trajectory: dict[str, Any] | None = None


@dataclass
class ScorerSpec:
    name: str
    fn: Callable[..., Any]
    is_builtin: bool = False


def exact_match() -> ScorerSpec:
    def _run(case: EvalCase, obs: Mapping[str, Any]) -> ScorerOutcome:
        exp = case.expected_output
        if exp is None or (isinstance(exp, Mapping) and ASSERTION_KEY in exp):
            return ScorerOutcome("SKIPPED", {})
        matched = strict_json_equal(obs.get("actual_output"), exp)
        return ScorerOutcome(
            status="PASS" if matched else "FAIL",
            metrics={"ExactMatch": "1.000000" if matched else "0.000000"},
            failure_reason=None if matched else "OUTPUT_MISMATCH",
        )

    return ScorerSpec(name="ExactMatch", fn=_run, is_builtin=True)


def structured_assertions() -> ScorerSpec:
    def _run(case: EvalCase, obs: Mapping[str, Any]) -> ScorerOutcome:
        exp = case.expected_output
        if not (isinstance(exp, Mapping) and ASSERTION_KEY in exp):
            return ScorerOutcome("SKIPPED", {})
        try:
            passed, failed = evaluate_aof_assertions(obs.get("actual_output"), exp)
        except ValueError as exc:
            return ScorerOutcome(
                status="ERROR",
                metrics={"StructuredAssertionPass": None},
                failure_reason=str(exc),
            )
        return ScorerOutcome(
            status="PASS" if passed else "FAIL",
            metrics={"StructuredAssertionPass": "1.000000" if passed else "0.000000"},
            failure_reason=None if passed else ("STRUCTURED_ASSERTION_FAILED:" + ",".join(failed)),
        )

    return ScorerSpec(name="StructuredAssertionPass", fn=_run, is_builtin=True)


def _tool_call_has_error(call: Mapping[str, Any]) -> bool:
    if call.get("error"):
        return True
    res = call.get("result")
    if isinstance(res, Mapping):
        if res.get("error") or res.get("ok") is False or res.get("success") is False:
            return True
        if str(res.get("status") or "").lower() in ("error", "failed", "timeout"):
            return True
    return False


def _match_tool_args_1to1(
    act_list: list[Mapping[str, Any]], exp_list: list[Mapping[str, Any]]
) -> Decimal:
    used: set[int] = set()
    matched = 0
    for exp_call in exp_list:
        for idx, act_call in enumerate(act_list):
            if idx in used:
                continue
            if act_call.get("name") == exp_call.get("name") and strict_json_equal(
                act_call.get("arguments") or {}, exp_call.get("arguments") or {}
            ):
                used.add(idx)
                matched += 1
                break
    return Decimal(matched) / Decimal(len(exp_list))


def _compute_tool_selection_score(
    exp_names: set[str], act_names: set[str], *, allow_extra: bool
) -> Decimal:
    if not exp_names and (not act_names or allow_extra):
        return Decimal("1")
    if not exp_names or not act_names:
        return Decimal("0")
    if allow_extra:
        return Decimal(len(exp_names & act_names)) / Decimal(len(exp_names))
    return (Decimal("2") * Decimal(len(exp_names & act_names))) / Decimal(
        len(exp_names) + len(act_names)
    )


def _collect_trajectory_failures(
    exp_tools: list[dict[str, Any]] | None,
    metrics: Mapping[str, str | None],
    summary: Mapping[str, Any],
    *,
    allow_extra: bool,
    forbid_identical: bool,
    require_recovery: bool,
    has_explicit_policy: bool,
) -> list[str]:
    failures: list[str] = []
    if exp_tools is not None:
        if not allow_extra and metrics.get("ToolSequenceMatch") == "0.000000":
            failures.append("TOOL_SEQUENCE_OR_ARGUMENT_MISMATCH")
        elif allow_extra:
            if metrics.get("ToolSelectionAccuracy") != "1.000000":
                failures.append("TOOL_SELECTION_MISMATCH")
            if exp_tools and metrics.get("ToolArgumentAccuracy") != "1.000000":
                failures.append("TOOL_ARGUMENT_MISMATCH")
    if has_explicit_policy:
        if summary["total_steps"] > summary["max_steps"]:
            failures.append("TRAJECTORY_MAX_STEPS_EXCEEDED")
        if forbid_identical and summary["identical_retries"] > 0:
            failures.append("TRAJECTORY_IDENTICAL_RETRY_LOOP")
        if require_recovery and summary["unrecovered_errors"] > 0:
            failures.append("TRAJECTORY_UNRECOVERED_TOOL_ERROR")
    return failures


def tool_trajectory(
    *,
    allow_extra_tools: bool | None = None,
    max_steps: int | None = None,
    forbid_identical_retries: bool | None = None,
    require_error_recovery: bool | None = None,
) -> ScorerSpec:
    def _run(case: EvalCase, obs: Mapping[str, Any]) -> ScorerOutcome:
        spec_pol = (
            case.case_verification_spec.get("trajectory_policy")
            if isinstance(case.case_verification_spec, Mapping)
            else None
        )
        pol = dict(spec_pol) if isinstance(spec_pol, Mapping) else {}
        if allow_extra_tools is not None:
            pol["allow_extra_tools"] = allow_extra_tools
        if max_steps is not None:
            pol["max_steps"] = max_steps
        if forbid_identical_retries is not None:
            pol["forbid_identical_retries"] = forbid_identical_retries
        if require_error_recovery is not None:
            pol["require_error_recovery"] = require_error_recovery

        exp_tools = case.expected_tools
        if exp_tools is None and not pol:
            return ScorerOutcome("SKIPPED", {})
        act_tools = obs.get("actual_tools")
        if act_tools is None:
            err_m = "ToolSequenceMatch" if exp_tools is not None else "TrajectoryEfficiency"
            return ScorerOutcome("ERROR", {err_m: None}, "MISSING_TOOL_OBSERVATION")

        act_list = [t for t in act_tools if isinstance(t, Mapping)]
        exp_list = [t for t in (exp_tools or ()) if isinstance(t, Mapping)]
        allow_extra = pol.get("allow_extra_tools") is True
        metrics: dict[str, str | None] = {}

        if exp_tools is not None:
            seq_ok = len(act_list) == len(exp_list) and all(
                a.get("name") == e.get("name")
                and strict_json_equal(a.get("arguments") or {}, e.get("arguments") or {})
                for a, e in zip(act_list, exp_list, strict=True)
            )
            metrics["ToolSequenceMatch"] = "1.000000" if seq_ok else "0.000000"
            exp_names = {str(e.get("name") or "") for e in exp_list if e.get("name")}
            act_names = {str(a.get("name") or "") for a in act_list if a.get("name")}
            sel_dec = _compute_tool_selection_score(exp_names, act_names, allow_extra=allow_extra)
            metrics["ToolSelectionAccuracy"] = six_decimal(sel_dec) or "0.000000"
            if exp_list:
                metrics["ToolArgumentAccuracy"] = (
                    six_decimal(_match_tool_args_1to1(act_list, exp_list)) or "0.000000"
                )

        total_steps = len(act_list)
        eff_max = (
            int(pol["max_steps"])
            if type(pol.get("max_steps")) is int and pol["max_steps"] >= 1
            else (max(len(exp_list) * 2, 10) if exp_tools is not None else 10)
        )
        forbid_id = pol.get("forbid_identical_retries", True) is not False
        require_rec = pol.get("require_error_recovery", True) is not False
        identical_retries = sum(
            1
            for prev, curr in zip(act_list, act_list[1:], strict=False)
            if prev.get("name") == curr.get("name")
            and strict_json_equal(prev.get("arguments") or {}, curr.get("arguments") or {})
        )
        step_factor = (
            Decimal("1") if total_steps <= eff_max else (Decimal(eff_max) / Decimal(total_steps))
        )
        dup_factor = (
            Decimal(total_steps - identical_retries) / Decimal(total_steps)
            if forbid_id and total_steps > 0
            else Decimal("1")
        )
        metrics["TrajectoryEfficiency"] = six_decimal(min(step_factor, dup_factor)) or "0.000000"

        err_indices = [i for i, c in enumerate(act_list) if _tool_call_has_error(c)]
        recovered = sum(
            1
            for i in err_indices
            if str(act_list[i].get("name") or "")
            and any(
                str(later.get("name") or "") == str(act_list[i].get("name") or "")
                and not _tool_call_has_error(later)
                for later in act_list[i + 1 :]
            )
        )
        rec_rate = Decimal("1") if not err_indices else (Decimal(recovered) / Decimal(len(err_indices)))
        metrics["ToolRecoveryRate"] = six_decimal(rec_rate) or "0.000000"

        summary = {
            "total_steps": total_steps,
            "max_steps": eff_max,
            "identical_retries": identical_retries,
            "error_calls": len(err_indices),
            "recovered_errors": recovered,
            "unrecovered_errors": len(err_indices) - recovered,
            **metrics,
        }
        failures = _collect_trajectory_failures(
            exp_tools,
            metrics,
            summary,
            allow_extra=allow_extra,
            forbid_identical=forbid_id,
            require_recovery=require_rec,
            has_explicit_policy=bool(pol),
        )
        return ScorerOutcome(
            status="FAIL" if failures else "PASS",
            metrics=metrics,
            failure_reason="; ".join(failures) or None,
            trajectory=summary,
        )

    return ScorerSpec(name="ToolTrajectory", fn=_run, is_builtin=True)


def source_attribution(*, recall_k: int | None = None) -> ScorerSpec:
    if recall_k is not None and (type(recall_k) is not int or recall_k < 1):
        raise ValueError("recall_k must be a positive integer")

    def _run(case: EvalCase, obs: Mapping[str, Any]) -> ScorerOutcome:
        exp_ctx = case.expected_contexts
        if exp_ctx is None:
            return ScorerOutcome("SKIPPED", {})
        act_ctx = obs.get("retrieved_contexts")
        if act_ctx is None:
            return ScorerOutcome(
                "ERROR",
                {"SourceAttributionAccuracy": None},
                "MISSING_CONTEXT_OBSERVATION",
            )
        exp_set = set(exp_ctx)
        act_list = [str(c) for c in act_ctx]
        attr_ok = set(act_list) == exp_set
        metrics: dict[str, str | None] = {
            "SourceAttributionAccuracy": "1.000000" if attr_ok else "0.000000"
        }
        if recall_k is not None and exp_set:
            top_k = set(act_list[:recall_k])
            rec = Decimal(len(exp_set & top_k)) / Decimal(len(exp_set))
            metrics[f"Recall@{recall_k}"] = six_decimal(rec) or "0.000000"
        return ScorerOutcome(
            status="PASS" if attr_ok else "FAIL",
            metrics=metrics,
            failure_reason=None if attr_ok else "SOURCE_ATTRIBUTION_MISMATCH",
        )

    return ScorerSpec(name="SourceAttributionAccuracy", fn=_run, is_builtin=True)


def default_scorers() -> list[ScorerSpec]:
    return [
        structured_assertions(),
        exact_match(),
        tool_trajectory(),
        source_attribution(),
    ]


def _canonical_custom_metric_name(raw_name: str) -> str:
    clean = raw_name.strip()
    if clean.startswith("custom."):
        clean = clean[len("custom.") :]
    if not _CUSTOM_NAME_RE.fullmatch(clean):
        raise ValueError(
            f"Custom scorer name '{raw_name}' must match ^[A-Za-z0-9_.-]{{1,64}}$"
        )
    return f"custom.{clean}"


def _bind_scorer_kwargs(fn: Callable[..., Any], case: EvalCase, obs: Mapping[str, Any]) -> dict[str, Any]:
    available = {
        "output": obs.get("actual_output"),
        "expected": case.expected_output,
        "input": case.input,
        "case": case,
        "tools": obs.get("actual_tools"),
        "contexts": obs.get("retrieved_contexts"),
    }
    sig = inspect.signature(fn)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return available
    return {name: available[name] for name in sig.parameters if name in available}


def _normalize_custom_score_return(
    metric_name: str, raw_result: Any, threshold_dec: Decimal
) -> ScorerOutcome:
    reason: str | None = None
    explicit_passed: bool | None = None
    target_name = metric_name

    if isinstance(raw_result, Score):
        val = raw_result.value
        reason = raw_result.reason
        explicit_passed = raw_result.passed
        if raw_result.name:
            target_name = _canonical_custom_metric_name(raw_result.name)
    else:
        val = raw_result

    if isinstance(val, bool):
        dec = Decimal("1") if val else Decimal("0")
    else:
        dec = to_finite_decimal(val)
    formatted = six_decimal(dec)
    if dec is None or formatted is None:
        return ScorerOutcome(
            status="ERROR",
            metrics={target_name: None},
            failure_reason=f"INVALID_CUSTOM_SCORE:{target_name}",
        )
    passed = explicit_passed if explicit_passed is not None else (dec >= threshold_dec)
    return ScorerOutcome(
        status="PASS" if passed else "FAIL",
        metrics={target_name: formatted},
        failure_reason=None if passed else (reason or f"CUSTOM_SCORER_FAILED:{target_name}"),
    )


def scorer(
    fn: Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    threshold: float | Decimal | str = "1.0",
) -> Any:
    """Decorator turning a sync or async Python function into a `custom.<name>` AgentOpsFlow scorer."""
    thresh_dec = to_finite_decimal(threshold)
    if thresh_dec is None:
        raise ValueError("scorer threshold must be a finite number")

    def _wrap(func: Callable[..., Any]) -> ScorerSpec:
        metric_name = _canonical_custom_metric_name(name or func.__name__)
        is_coro = inspect.iscoroutinefunction(func)

        async def _run_async(case: EvalCase, obs: Mapping[str, Any]) -> ScorerOutcome:
            try:
                kwargs = _bind_scorer_kwargs(func, case, obs)
                raw = await func(**kwargs) if is_coro else func(**kwargs)
                if inspect.isawaitable(raw):
                    raw = await raw
                return _normalize_custom_score_return(metric_name, raw, thresh_dec)
            except Exception as exc:
                return ScorerOutcome(
                    status="ERROR",
                    metrics={metric_name: None},
                    failure_reason=f"CUSTOM_SCORER_EXCEPTION:{metric_name}:{type(exc).__name__}",
                )

        return ScorerSpec(name=metric_name, fn=_run_async, is_builtin=False)

    return _wrap(fn) if fn is not None else _wrap
